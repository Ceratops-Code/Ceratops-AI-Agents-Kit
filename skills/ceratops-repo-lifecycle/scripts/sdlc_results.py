"""Capture SDLC results and explicitly verify saved release-bundle build receipts.

The read-only CLI checks a receipt against an independently supplied release
selection and the files under its bundle root. It does not build, run tests,
install, establish provenance, or freeze files against later changes. Ordinary
command-output capture remains independent of artifact filesystem access.
"""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import pathlib
import re
import stat
import subprocess
import sys
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import jsonschema

STEP_RESULT_BYTES = 65536
STEP_RESULT_DEPTH = 64
COMMITTED_BUILD_RECEIPT_SCHEMA = "ceratops-build-result.v4"
ARTIFACT_RECEIPT_SCHEMA = "ceratops-artifact-receipt.v1"
NEW_RECEIPT_BYTES = 1024 * 1024
REPOSITORY_CHECK_SUMMARY_PATH = ".ceratops/check_summary.json"
CHECK_SUMMARY_BYTES = 16 * 1024 * 1024
NEW_RECEIPT_SCHEMAS = frozenset(
    {COMMITTED_BUILD_RECEIPT_SCHEMA, ARTIFACT_RECEIPT_SCHEMA}
)
ARTIFACT_IDENTITY_FIELDS = (
    "repository", "releaseBundle", "storageKey", "version", "target", "attemptId",
)
ARTIFACT_SELECTION_FIELDS = frozenset(
    {*ARTIFACT_IDENTITY_FIELDS, "finalCommit", "acceptance"}
)
OPERATION_RESULT_SCHEMA = (
    pathlib.Path(__file__).resolve().parents[1]
    / "references"
    / "schemas"
    / "operation-result.v1.schema.json"
)


class StepResultError(ValueError):
    """A declared operation result is missing or violates its contract."""


@dataclass(frozen=True)
class LoadedReceipt:
    """One validated new-format record plus its exact stored bytes and hash."""

    value: dict[str, Any]
    raw: bytes
    sha256: str


@dataclass(frozen=True)
class CompletedArtifactSelection:
    """A verified saved receipt chain and the retained paths it selected."""

    receipt_path: pathlib.Path
    identity: dict[str, Any]
    final_commit: str
    artifacts: tuple[pathlib.Path, ...]
    dependencies: tuple[pathlib.Path, ...]
    supporting_files: tuple[pathlib.Path, ...]
    git_files: tuple[str, ...]
    recorded_acceptance: dict[str, Any]
    artifact_receipt: LoadedReceipt
    build_receipt: LoadedReceipt
    installation_artifact: pathlib.Path | None = None
    members: tuple[CompletedArtifactSelection, ...] = ()


def _unique_result_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject ambiguous JSON members rather than silently replace receipt values."""

    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate result member.")
        value[key] = item
    return value


@lru_cache(maxsize=2)
def _operation_result_validator(definition: str | None = None) -> jsonschema.Draft202012Validator:
    """Load the installed canonical operation-result schema once per process."""

    try:
        schema = json.loads(OPERATION_RESULT_SCHEMA.read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator.check_schema(schema)
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        jsonschema.SchemaError,
    ) as exc:
        raise StepResultError(f"Operation-result schema is invalid: {exc}") from exc
    if definition is not None:
        schema = {"$ref": "#/$defs/" + definition, "$defs": schema["$defs"]}
    return jsonschema.Draft202012Validator(schema)


def _raise_required(message: str, expected_schema: str | None) -> None:
    if expected_schema is not None:
        raise StepResultError(message)


def capture_step_result(
    stdout: str,
    *,
    require_identity: bool = True,
    expected_schema: str | None = None,
    expected_stage: str | None = None,
) -> dict[str, Any]:
    """Retain a whole JSON receipt without forwarding logs or interpreting success.

    Successful output requires nonempty schema/status strings; a failed command
    may preserve any complete JSON object from either stream. Parsing never
    scans log fragments. Oversized output gets a
    content-free omission marker; malformed and ordinary output stay suppressed.
    Container depth is bounded so downstream checkpoint readers can decode it.
    When an SDLC action declares ``result-schema``, malformed or absent output
    raises ``StepResultError``. The caller must retain command completion and
    must not replay a side effect merely to recover its result.
    """

    if len(stdout.encode("utf-8")) > STEP_RESULT_BYTES:
        _raise_required("Required operation result exceeds the stdout limit.", expected_schema)
        return {"result_omitted": "stdout_limit"}
    try:
        value = json.loads(stdout, object_pairs_hook=_unique_result_object)
        if not isinstance(value, dict) or (require_identity and not all(
            isinstance(value.get(key), str) and value[key].strip()
            for key in ("schema", "status")
        )):
            _raise_required("Required operation result is not one complete JSON object.", expected_schema)
            return {}
        pending: list[tuple[dict[str, Any] | list[Any], int]] = [(value, 1)]
        while pending:
            container, depth = pending.pop()
            if depth > STEP_RESULT_DEPTH:
                _raise_required("Required operation result exceeds the nesting limit.", expected_schema)
                return {}
            children = container.values() if isinstance(container, dict) else container
            pending.extend(
                (child, depth + 1)
                for child in children
                if isinstance(child, (dict, list))
            )
        # Reject non-finite numbers, including exponent overflow, at every depth.
        json.dumps(value, allow_nan=False)
    except StepResultError:
        raise
    except (ValueError, RecursionError) as exc:
        _raise_required(f"Required operation result is invalid JSON: {exc}", expected_schema)
        return {}
    if expected_schema is not None:
        errors = list(_operation_result_validator().iter_errors(value))
        if errors:
            error = jsonschema.exceptions.best_match(errors) or errors[0]
            location = ".".join(str(part) for part in error.absolute_path)
            suffix = f" at {location}" if location else ""
            raise StepResultError(
                f"Required operation result violates the canonical schema{suffix}: "
                f"{error.message}"[:1024]
            )
        if value.get("schema") != expected_schema:
            raise StepResultError(
                "Required operation result schema differs from the SDLC declaration."
            )
        if expected_stage is not None and value.get("stage") != expected_stage:
            raise StepResultError(
                "Required repository-stage result differs from the selected SDLC stage."
            )
        if value.get("status") != "passed":
            raise StepResultError(
                "A successful SDLC command must emit a passed terminal result."
            )
    return {"result": value}


def _plain_path(
    path: pathlib.Path,
    *,
    directory: bool = False,
    label: str = "Build receipt",
) -> tuple[pathlib.Path, os.stat_result]:
    """Reject link/reparse traversal and non-regular payloads before opening them.

    Check ancestors too: checking just the final filename would allow a directory
    junction or symlink to redirect a relative bundle path outside the bundle.
    Hard-linked payloads are rejected so separate paths cannot alias one file.
    """

    path = path.absolute()
    for current in (*reversed(path.parents), path):
        info = current.lstat()
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise StepResultError(f"{label} path traverses a link: {current}")
        if current != path or directory:
            if not stat.S_ISDIR(info.st_mode):
                raise StepResultError(f"{label} directory is not a directory: {current}")
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise StepResultError(f"{label} file must be regular and unlinked: {current}")
    return path.resolve(strict=True), info


def _file_state(info: os.stat_result) -> tuple[int, ...]:
    """Bind a descriptor to file identity, byte count and content modification time.

    Windows can change ctime when resolving/opening an unchanged file, so it is
    not content-change evidence. Payload bytes are also checked by size and hash.
    """

    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _bundle_relative_path(
    value: str,
    *,
    label: str = "build receipt",
) -> pathlib.PurePosixPath:
    """Require one portable spelling; reject Windows aliases even on POSIX."""

    parts = value.split("/")
    if (not value or any(part in {"", ".", ".."} for part in parts)
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or "\\" in value or ":" in value or ntpath.isreserved(value)
            or any(part.endswith((" ", ".")) for part in parts)):
        raise StepResultError(f"Unsafe {label} path: {value!r}")
    return pathlib.PurePosixPath(value)


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON number: {value}")


def _canonical_new_receipt_bytes(value: Mapping[str, Any]) -> bytes:
    """Return the sole UTF-8/LF representation used by new receipt producers."""

    try:
        text = json.dumps(
            value,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, UnicodeError, ValueError) as exc:
        raise StepResultError(f"New receipt cannot be serialized: {exc}") from exc
    return (text + "\n").encode("utf-8")


def _receipt_file_key(value: Mapping[str, Any]) -> tuple[str, str]:
    return str(value["root"]), str(value["path"])


def _receipt_file_identity(
    value: Mapping[str, Any],
) -> tuple[str, str, int, str]:
    return (
        str(value["root"]),
        str(value["path"]),
        int(value["size"]),
        str(value["sha256"]),
    )


def _require_unique(values: Sequence[Any], message: str) -> None:
    if len(values) != len(set(values)):
        raise StepResultError(message)


def artifact_storage_key(*, deliverable: str | None = None, bundle: str | None = None) -> str:
    """Derive a fixed member or bundle location from its declared logical name."""
    slug = r"[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*"
    if deliverable is not None and bundle is None:
        match = re.fullmatch(rf"deliverables\.({slug})\.({slug})", deliverable)
        if match:
            return f"members/{match[1]}/{match[2]}"
    if bundle is not None and deliverable is None and re.fullmatch(slug, bundle):
        return "bundles/" + bundle
    raise StepResultError("Supply one declared deliverable or release bundle name.")


def receipt_storage_key(identity: Mapping[str, Any]) -> str:
    """Read the native receipt's location; prior supported receipts keep theirs."""
    key = identity.get("storageKey")
    if key is None:
        key = identity["releaseBundle"]
    slug = r"[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*"
    if not isinstance(key, str) or not re.fullmatch(rf"(?:{slug}|members/{slug}/{slug}|bundles/{slug})", key):
        raise StepResultError("Receipt storage key has invalid path segments.")
    return key


def artifact_identity(repository, key, version, target, attempt_id=None):
    """Create identities using a structured key; keep native older records readable."""
    value = {"repository": repository, "storageKey" if "/" in key else "releaseBundle": key,
             "version": version, "target": target}
    receipt_storage_key(value)
    if attempt_id is not None:
        value["attemptId"] = attempt_id
    return value

def _expected_build_receipt_paths(identity: Mapping[str, Any], recorded_path: str = "") -> set[str]:
    base = f"{receipt_storage_key(identity)}/{identity['version']}"
    paths = {
        f"{base}/build_receipt.json",
        f"{base}/{identity['target']}/build_receipt.json",
        f"{base}/receipt.json",
        f"{base}/{identity['target']}/receipt.json",
    }
    if recorded_path:
        # The tagged file uses the exact path recorded at completion. Its
        # directory prefix is data; the identity still owns the path suffix.
        _bundle_relative_path(recorded_path, label="committed build receipt")
        return {recorded_path} if any(recorded_path.endswith("/" + path) for path in paths) else set()
    return {".ceratops/build/" + path for path in paths}


def _validate_committed_build_receipt(value: Mapping[str, Any]) -> None:
    """Enforce cross-field identities that JSON Schema cannot express."""

    identity = value["identity"]
    targets = list(value["requiredTargets"])
    if identity["target"] not in targets:
        raise StepResultError("Committed build receipt target is not required.")

    receipt_path = str(value["receiptPath"])
    _bundle_relative_path(receipt_path, label="committed build receipt")
    if receipt_path not in _expected_build_receipt_paths(identity, receipt_path):
        raise StepResultError("Committed build receipt path does not match its identity.")
    summary = value.get("checkSummary")
    if summary is not None:
        expected = str(pathlib.PurePosixPath(receipt_path).with_name("check_summary.json"))
        if (value["tag"] != f'{receipt_storage_key(identity)}/{identity["version"]}'
                or summary["root"] != "git" or summary["path"] != expected):
            raise StepResultError("Build tag or check-summary path does not match its identity.")

    inputs = list(value["artifactInputs"]) + list(value["checkInputs"])
    input_ids = [str(item["id"]) for item in inputs]
    if "sourceDefinition" in value:
        source = value["sourceDefinition"]
        _bundle_relative_path(source["sdlcPath"], label="source SDLC declaration")
        if source["deliverable"] + ".actions.build" != value["commandsAndSettings"]["operation"]:
            raise StepResultError("Source declaration does not name this build's deliverable.")
        input_ids.append(source["id"])
    _require_unique(input_ids, "Committed build receipt has duplicate input IDs.")

    dependencies = list(value["dependencies"])
    dependency_ids = [
        (
            str(item["repository"]),
            receipt_storage_key(item),
            str(item["version"]),
            str(item["target"]),
        )
        for item in dependencies
    ]
    _require_unique(
        dependency_ids,
        "Committed build receipt has duplicate dependency identities.",
    )
    for dependency in dependencies:
        if (
            dependency["repository"] == identity["repository"]
            and receipt_storage_key(dependency) == receipt_storage_key(identity)
        ):
            raise StepResultError("Committed build receipt cannot depend on itself.")

    inventory = [
        *inputs,
        *value["artifacts"],
        *value["supportingFiles"],
        *(
            artifact
            for dependency in dependencies
            for artifact in dependency["artifacts"]
        ),
    ]
    inventory_keys: list[tuple[str, str]] = []
    for item in inventory:
        _bundle_relative_path(str(item["path"]), label="committed build receipt")
        inventory_keys.append(_receipt_file_key(item))
    _require_unique(
        inventory_keys,
        "Committed build receipt has duplicate rooted file paths.",
    )

    artifacts = {
        _receipt_file_key(item): item
        for item in value["artifacts"]
    }
    if any(item["root"] != "store" for item in value["artifacts"]):
        raise StepResultError("Committed build artifacts must use the store root.")
    if any(
        item["root"] != "store"
        for dependency in dependencies
        for item in dependency["artifacts"]
    ):
        raise StepResultError("Committed dependency artifacts must use the store root.")

    if "members" in value:
        members = value["members"]
        _require_unique([(item["deliverable"], item["identity"]["target"]) for item in members],
                        "Bundle repeats a member target.")
        for member in members:
            member_key = artifact_storage_key(deliverable=member["deliverable"])
            if (receipt_storage_key(member["identity"]) != member_key
                    or member["tag"] != member_key + "/" + member["identity"]["version"]
                    or member["buildReceipt"]["root"] != "git"
                    or member["buildReceipt"]["path"] not in _expected_build_receipt_paths(
                        member["identity"], member["buildReceipt"]["path"])):
                raise StepResultError("Bundle member reference disagrees with its identity.")
    else:
        installation = value["installationArtifactPath"]
        _bundle_relative_path(installation, label="installation artifact")
        if ("store", installation) not in artifacts:
            raise StepResultError("Installation path does not name one recorded artifact.")

    source_results = list(value["sourceChecks"])
    artifact_results = list(value["artifactTests"])
    result_keys = [
        ("source-check", str(item["id"]), str(item["version"]))
        for item in source_results
    ] + [
        ("artifact-test", str(item["id"]), str(item["version"]))
        for item in artifact_results
    ]
    _require_unique(result_keys, "Committed build receipt has duplicate check results.")
    required_keys = [
        (str(item["kind"]), str(item["id"]), str(item["version"]))
        for item in value["requiredChecks"]
    ]
    _require_unique(required_keys, "Committed build receipt repeats a required check.")
    if set(required_keys) != set(result_keys):
        raise StepResultError(
            "Committed build receipt required checks do not match completed results."
        )

    known_inputs = set(input_ids)
    for result in source_results:
        if not set(result["inputs"]).issubset(known_inputs):
            raise StepResultError(
                "Source-check result names an unknown applicable input."
            )

    tested: set[tuple[str, str]] = set()
    for result in artifact_results:
        references = [_receipt_file_key(item) for item in result["artifacts"]]
        _require_unique(
            references,
            "Artifact-test result repeats an artifact reference.",
        )
        for reference in result["artifacts"]:
            _bundle_relative_path(
                str(reference["path"]), label="committed build receipt"
            )
            artifact = artifacts.get(_receipt_file_key(reference))
            if artifact is None or artifact["sha256"] != reference["sha256"]:
                raise StepResultError(
                    "Artifact-test result does not identify one recorded artifact."
                )
            key = _receipt_file_key(reference)
            tested.add(key)
    if artifact_results and tested != set(artifacts):
        raise StepResultError("Artifact tests do not cover every recorded artifact.")

    supporting = {
        _receipt_file_identity(item)
        for item in value["supportingFiles"]
    }
    if any(
        item["type"] == "supporting-log" and item["root"] != "store"
        for item in value["supportingFiles"]
    ):
        raise StepResultError("Completed supporting logs must use the store root.")
    evidence = [
        item
        for result in [*source_results, *artifact_results]
        for item in result["evidence"]
    ]
    for item in evidence:
        _bundle_relative_path(str(item["path"]), label="committed build receipt")
        if _receipt_file_identity(item) not in supporting:
            raise StepResultError(
                "Check evidence must identify one recorded supporting file."
            )

    result_paths = list(value["committedResultPaths"])
    for path in result_paths:
        _bundle_relative_path(str(path), label="committed result")
    expected_results = {receipt_path} | {
        str(item["path"])
        for item in evidence
        if item["root"] == "git"
    }
    if summary is not None:
        expected_results.add(summary["path"])
    if set(result_paths) != expected_results:
        raise StepResultError(
            "Committed result paths must name only the receipt and Git evidence."
        )

    tools = ([] if "members" in value else
             [*value["platformAndTools"]["runtimes"], *value["platformAndTools"]["tools"]])
    _require_unique(
        [str(item["id"]) for item in tools],
        "Portable receipt context has duplicate tool identities.",
    )


def _validate_artifact_receipt(value: Mapping[str, Any]) -> None:
    identity = value["identity"]
    build_receipt = value["buildReceipt"]
    _bundle_relative_path(str(build_receipt["path"]), label="artifact receipt")
    if build_receipt["root"] != "git":
        raise StepResultError("Artifact receipt must link a Git build receipt.")
    if build_receipt["path"] not in _expected_build_receipt_paths(identity, build_receipt["path"]):
        raise StepResultError("Artifact receipt build path does not match its identity.")
    for path in value["artifactPaths"]:
        _bundle_relative_path(str(path), label="artifact receipt")
        if pathlib.PurePosixPath(path).name == "artifact-receipt.json":
            raise StepResultError("Artifact receipt cannot list itself as an artifact.")


def _validate_new_receipt(value: Mapping[str, Any], expected_schema: str) -> None:
    if expected_schema not in NEW_RECEIPT_SCHEMAS:
        raise StepResultError(f"Unsupported new receipt schema: {expected_schema}")
    if value.get("schema") != expected_schema:
        raise StepResultError(f"Receipt schema must be {expected_schema}.")
    errors = list(_operation_result_validator().iter_errors(value))
    if errors:
        error = jsonschema.exceptions.best_match(errors) or errors[0]
        location = ".".join(str(part) for part in error.absolute_path)
        raise StepResultError(
            f"{expected_schema} violates its schema at {location or '<root>'}: "
            f"{error.message}"[:1024]
        )
    if expected_schema == COMMITTED_BUILD_RECEIPT_SCHEMA:
        _validate_committed_build_receipt(value)
    else:
        _validate_artifact_receipt(value)


def encode_new_receipt(value: Mapping[str, Any]) -> bytes:
    """Serialize a receipt within the same byte bound enforced by its reader."""

    if not isinstance(value, Mapping):
        raise StepResultError("New receipt must be one JSON object.")
    schema = value.get("schema")
    if not isinstance(schema, str):
        raise StepResultError("New receipt must declare its schema.")
    _validate_new_receipt(value, schema)
    raw = _canonical_new_receipt_bytes(value)
    if len(raw) > NEW_RECEIPT_BYTES:
        raise StepResultError("New receipt exceeds the JSON size limit.")
    return raw


def _parse_new_receipt(
    raw: bytes,
    *,
    expected_schema: str,
    label: str,
) -> LoadedReceipt:
    if not isinstance(raw, bytes):
        raise StepResultError(f"{label} bytes must be a bytes object.")
    if len(raw) > NEW_RECEIPT_BYTES:
        raise StepResultError(f"{label} exceeds the JSON size limit.")
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_result_object,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise StepResultError(f"{label} is not one valid UTF-8 JSON object: {exc}") from exc
    if not isinstance(value, dict):
        raise StepResultError(f"{label} must be one JSON object.")
    _validate_new_receipt(value, expected_schema)
    canonical = _canonical_new_receipt_bytes(value)
    if raw != canonical:
        raise StepResultError(f"{label} does not use canonical UTF-8/LF JSON bytes.")
    return LoadedReceipt(value=value, raw=raw, sha256=hashlib.sha256(raw).hexdigest())


def parse_committed_build_receipt(raw: bytes) -> LoadedReceipt:
    """Read canonical committed-receipt bytes without consulting live files."""

    return _parse_new_receipt(
        raw,
        expected_schema=COMMITTED_BUILD_RECEIPT_SCHEMA,
        label="Committed build receipt",
    )


def parse_artifact_receipt(raw: bytes) -> LoadedReceipt:
    """Read canonical artifact-receipt bytes without following its links."""

    return _parse_new_receipt(
        raw,
        expected_schema=ARTIFACT_RECEIPT_SCHEMA,
        label="Artifact receipt",
    )


def _read_new_receipt(
    path: pathlib.Path,
    *,
    expected_schema: str,
    label: str,
) -> LoadedReceipt:
    try:
        checked, before = _plain_path(pathlib.Path(path), label=label)
        if before.st_size > NEW_RECEIPT_BYTES:
            raise StepResultError(f"{label} exceeds the JSON size limit.")
        with checked.open("rb") as stream:
            if _file_state(os.fstat(stream.fileno())) != _file_state(before):
                raise StepResultError(f"{label} changed before reading.")
            raw = stream.read(NEW_RECEIPT_BYTES + 1)
            after = os.fstat(stream.fileno())
        if (
            _file_state(after) != _file_state(before)
            or _file_state(_plain_path(checked, label=label)[1]) != _file_state(before)
        ):
            raise StepResultError(f"{label} changed while reading.")
        return _parse_new_receipt(
            raw,
            expected_schema=expected_schema,
            label=label,
        )
    except StepResultError:
        raise
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise StepResultError(f"Cannot read {label.lower()}: {exc}"[:1024]) from exc


def read_committed_build_receipt(path: pathlib.Path) -> LoadedReceipt:
    """Read one canonical ``ceratops-build-result.v4`` file and hash its bytes."""

    return _read_new_receipt(
        path,
        expected_schema=COMMITTED_BUILD_RECEIPT_SCHEMA,
        label="Committed build receipt",
    )


def read_artifact_receipt(path: pathlib.Path) -> LoadedReceipt:
    """Read one canonical ``ceratops-artifact-receipt.v1`` file and hash its bytes."""

    return _read_new_receipt(
        path,
        expected_schema=ARTIFACT_RECEIPT_SCHEMA,
        label="Artifact receipt",
    )


def _verify_bundle_file(
    root: pathlib.Path,
    record: Mapping[str, Any],
) -> pathlib.Path:
    """Hash a bounded regular file, detecting replacement or modification on read."""

    path, before = _plain_path(root.joinpath(*_bundle_relative_path(record["path"]).parts))
    if not path.is_relative_to(root):
        raise StepResultError(f"Build receipt path escapes the bundle: {record['path']}")
    if before.st_size != record["size"]:
        raise StepResultError(f"Build receipt size mismatch: {record['path']}")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        if _file_state(os.fstat(stream.fileno())) != _file_state(before):
            raise StepResultError(f"Build artifact changed before reading: {record['path']}")
        # At most the declared bytes plus one are read, even if another process
        # grows the file continuously. A directory/FIFO/device never reaches here.
        while chunk := stream.read(min(1024 * 1024, record["size"] + 1 - size)):
            digest.update(chunk)
            size += len(chunk)
        after = os.fstat(stream.fileno())
    if (_file_state(after) != _file_state(before)
            or _file_state(_plain_path(path)[1]) != _file_state(before)):
        raise StepResultError(f"Build artifact changed while reading: {record['path']}")
    if size != record["size"]:
        raise StepResultError(f"Build receipt size mismatch: {record['path']}")
    if digest.hexdigest() != record["sha256"]:
        raise StepResultError(f"Build receipt SHA-256 mismatch: {record['path']}")
    return path


def _validated_artifact_selection(
    expected: Mapping[str, Any] | None,
    *,
    direct_receipt: bool,
    tag: str | None,
) -> dict[str, Any]:
    """Validate independent caller identity without deriving it from a receipt."""

    if expected is None:
        selection: dict[str, Any] = {}
    elif isinstance(expected, Mapping):
        selection = dict(expected)
    else:
        raise StepResultError("Expected artifact selection must be an object.")
    unknown = sorted(set(selection) - ARTIFACT_SELECTION_FIELDS)
    if unknown:
        raise StepResultError(f"Unknown artifact selection field: {unknown[0]}")
    for field in ARTIFACT_IDENTITY_FIELDS:
        if field in selection and (
            not isinstance(selection[field], str) or not selection[field].strip()
        ):
            raise StepResultError(f"Artifact selection field must be text: {field}")
    if "finalCommit" in selection and not _is_git_commit(selection["finalCommit"]):
        raise StepResultError("Artifact selection finalCommit must be a lowercase SHA-1.")
    if "acceptance" in selection:
        acceptance = selection["acceptance"]
        if (
            not isinstance(acceptance, Mapping)
            or set(acceptance) != {"operation", "id"}
            or not all(
                isinstance(acceptance[field], str) and acceptance[field].strip()
                for field in ("operation", "id")
            )
        ):
            raise StepResultError(
                "Artifact selection acceptance must supply operation and id."
            )
        selection["acceptance"] = dict(acceptance)
    if tag is not None and (not isinstance(tag, str) or not tag.strip()):
        raise StepResultError("Artifact selection tag must be nonempty text.")
    if not direct_receipt:
        required = {"repository", "version", "target"}
        if not ({"releaseBundle", "storageKey"} & selection.keys()):
            raise StepResultError("Selected artifact identity has no storage key.")
        missing = sorted(required - set(selection))
        if missing:
            raise StepResultError(
                f"Selected artifact identity is missing: {missing[0]}"
            )
        if tag is None and not {"finalCommit", "acceptance"}.issubset(selection):
            raise StepResultError(
                "An accepted-operation selection requires finalCommit and acceptance."
            )
    return selection


def _is_git_commit(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 40
        and all(character in "0123456789abcdef" for character in value)
    )


def _git_output(
    repository: pathlib.Path,
    arguments: Sequence[str],
    *,
    label: str,
    limit: int = 4096,
) -> bytes:
    """Run one bounded read-only Git query without involving the checkout files."""

    try:
        completed = subprocess.run(
            ["git", "-C", str(repository), *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise StepResultError(f"Cannot run Git for {label}: {exc}"[:1024]) from exc
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        suffix = f": {detail}" if detail else ""
        raise StepResultError(f"Git could not read {label}{suffix}"[:1024])
    if len(completed.stdout) > limit:
        raise StepResultError(f"Git returned oversized data for {label}.")
    return completed.stdout


def _git_common_directory(repository: pathlib.Path) -> pathlib.Path:
    raw = _git_output(
        repository,
        ["rev-parse", "--path-format=absolute", "--git-common-dir"],
        label="the common directory",
    )
    try:
        value = raw.decode("utf-8").strip()
    except UnicodeError as exc:
        raise StepResultError("Git common directory is not UTF-8.") from exc
    if not value or "\n" in value or "\r" in value:
        raise StepResultError("Git common directory is invalid.")
    path = pathlib.Path(value)
    if not path.is_absolute():
        path = repository / path
    return _plain_path(path, directory=True, label="Git common directory")[0]


def _resolve_git_tag(repository: pathlib.Path, tag: str) -> str:
    ref = f"refs/tags/{tag}"
    _git_output(
        repository,
        ["check-ref-format", ref],
        label=f"tag name {tag!r}",
    )
    raw = _git_output(
        repository,
        ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
        label=f"tag {tag!r}",
    )
    try:
        commit = raw.decode("ascii").strip()
    except UnicodeError as exc:
        raise StepResultError(f"Git tag {tag!r} did not resolve to a commit.") from exc
    if not _is_git_commit(commit):
        raise StepResultError(f"Git tag {tag!r} did not resolve to a SHA-1 commit.")
    return commit


def _git_blob_oid(
    repository: pathlib.Path,
    commit: str,
    path: str,
) -> str:
    """Resolve one literal regular-file path in a commit and reject links."""

    raw = _git_output(
        repository,
        [
            "ls-tree",
            "-z",
            "--full-name",
            commit,
            "--",
            f":(literal){path}",
        ],
        label=f"{path!r} at {commit}",
        limit=NEW_RECEIPT_BYTES + 256,
    )
    if not raw or not raw.endswith(b"\0") or b"\0" in raw[:-1]:
        raise StepResultError(f"Git path is missing or ambiguous at {commit}: {path}")
    try:
        metadata, returned_path = raw[:-1].split(b"\t", 1)
        mode, object_type, oid = metadata.split(b" ")
    except ValueError as exc:
        raise StepResultError(f"Git returned an invalid tree entry for: {path}") from exc
    if returned_path != path.encode("utf-8"):
        raise StepResultError(f"Git returned a different path for: {path}")
    if object_type != b"blob" or mode not in {b"100644", b"100755"}:
        raise StepResultError(f"Git path is not a supported regular file: {path}")
    try:
        value = oid.decode("ascii")
    except UnicodeError as exc:
        raise StepResultError(f"Git returned an invalid object ID for: {path}") from exc
    if not _is_git_commit(value):
        raise StepResultError(f"Git returned an invalid object ID for: {path}")
    return value


def _read_git_record(
    repository: pathlib.Path,
    commit: str,
    record: Mapping[str, Any],
    *,
    capture: bool = False,
) -> bytes | None:
    """Hash one exact Git blob at C; capture only bounded receipt bytes."""

    path = str(record["path"])
    _bundle_relative_path(path, label="Git receipt")
    oid = _git_blob_oid(repository, commit, path)
    raw_size = _git_output(
        repository,
        ["cat-file", "-s", oid],
        label=f"the size of {path!r}",
    )
    try:
        object_size = int(raw_size.decode("ascii").strip())
    except (UnicodeError, ValueError) as exc:
        raise StepResultError(f"Git returned an invalid size for: {path}") from exc
    if object_size != record["size"]:
        raise StepResultError(f"Git receipt size mismatch: {path}")
    if capture and object_size > NEW_RECEIPT_BYTES:
        raise StepResultError("Committed build receipt exceeds the JSON size limit.")

    try:
        process = subprocess.Popen(
            ["git", "-C", str(repository), "cat-file", "blob", oid],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise StepResultError(f"Cannot read Git blob for {path}: {exc}"[:1024]) from exc
    digest = hashlib.sha256()
    size = 0
    chunks: list[bytes] = []
    try:
        if process.stdout is None:
            raise StepResultError(f"Cannot read Git blob for: {path}")
        while chunk := process.stdout.read(1024 * 1024):
            size += len(chunk)
            if size > object_size:
                process.kill()
                raise StepResultError(f"Git blob exceeded its recorded size: {path}")
            digest.update(chunk)
            if capture:
                chunks.append(chunk)
        process.stdout.close()
        returncode = process.wait()
    except BaseException:
        if process.poll() is None:
            process.kill()
            process.wait()
        raise
    if returncode != 0:
        raise StepResultError(f"Git could not stream the recorded file: {path}")
    if size != record["size"]:
        raise StepResultError(f"Git receipt size mismatch: {path}")
    if digest.hexdigest() != record["sha256"]:
        raise StepResultError(f"Git receipt SHA-256 mismatch: {path}")
    return b"".join(chunks) if capture else None


def _artifact_receipt_locations(
    store_root: pathlib.Path,
    identity: Mapping[str, Any],
) -> tuple[pathlib.Path, ...]:
    base = f"{receipt_storage_key(identity)}/{identity['version']}"
    direct = _bundle_relative_path(
        f"{base}/artifact-receipt.json", label="artifact selection"
    )
    targeted = _bundle_relative_path(
        f"{base}/{identity['target']}/artifact-receipt.json",
        label="artifact selection",
    )
    worktrees = store_root / "worktrees"
    # Find this exact tagged version, never another worktree's build history.
    # Unfinished _in-test directories cannot supply accepted artifacts.
    local = tuple(
        path for checkout in sorted(worktrees.iterdir()) if checkout.is_dir()
        for path in (checkout.joinpath(*direct.parts), checkout.joinpath(*targeted.parts))
    ) if worktrees.is_dir() else ()
    return (
        *local,
        store_root.joinpath("beta-stable", *direct.parts),
        store_root.joinpath("beta-stable", *targeted.parts),
    )


def _selected_artifact_receipt_path(
    store_root: pathlib.Path,
    expected: Mapping[str, Any],
) -> pathlib.Path:
    candidates = _artifact_receipt_locations(store_root, expected)
    existing = [path for path in candidates if os.path.lexists(path)]
    if not existing:
        raise StepResultError("Selected artifact receipt does not exist.")
    if len(existing) != 1:
        # Retention may keep the same immutable receipt in the original and
        # beta/stable pools. Different receipt bytes are never interchangeable.
        receipts = [read_artifact_receipt(path) for path in existing]
        if len({receipt.sha256 for receipt in receipts}) != 1:
            raise StepResultError("Selected artifact receipt location is ambiguous.")
        retained = [path for path in existing if path.is_relative_to(store_root / "beta-stable")]
        if len(retained) != 1:
            raise StepResultError("Selected artifact receipt location is ambiguous.")
        return retained[0]
    return existing[0]


def _verify_receipt_inventory(
    repository: pathlib.Path,
    store_root: pathlib.Path,
    commit: str,
    receipt: Mapping[str, Any],
) -> tuple[
    tuple[pathlib.Path, ...],
    tuple[pathlib.Path, ...],
    tuple[pathlib.Path, ...],
    tuple[str, ...],
]:
    artifacts = list(receipt["artifacts"])
    dependencies = [
        artifact
        for dependency in receipt["dependencies"]
        for artifact in dependency["artifacts"]
    ]
    supporting = list(receipt["supportingFiles"])
    if "checkSummary" in receipt:
        supporting.append(receipt["checkSummary"])
    records = [
        *receipt["artifactInputs"],
        *receipt["checkInputs"],
        *dependencies,
        *artifacts,
        *supporting,
    ]
    store_paths: dict[tuple[str, str], pathlib.Path] = {}
    git_paths: list[str] = []
    if "sourceDefinition" in receipt:
        from ceratops_repo_compatibility_engine.sdlc_contract_validation import deliverable_source_files

        git_paths.extend(deliverable_source_files(repository, receipt["sourceDefinition"],
                                                   commit=receipt["preTestCommit"]))
    for record in records:
        key = _receipt_file_key(record)
        if record["root"] == "git":
            _read_git_record(repository, commit, record)
            git_paths.append(str(record["path"]))
        else:
            store_paths[key] = _verify_bundle_file(store_root, record)
    return (
        tuple(store_paths[_receipt_file_key(item)] for item in artifacts),
        tuple(store_paths[_receipt_file_key(item)] for item in dependencies),
        tuple(
            store_paths[_receipt_file_key(item)]
            for item in supporting
            if item["root"] == "store"
        ),
        tuple(git_paths),
    )


def parse_check_summary(raw: bytes, *, requested_check: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Read self-contained check facts; missing historical facts grant no reuse."""
    if len(raw) > CHECK_SUMMARY_BYTES:
        raise ValueError("Check summary exceeds the size limit.")
    value = json.loads(raw)
    if (not isinstance(value, dict)
            or set(value) != {"schema", "inputGroups", "checkGroups", "checks"}
            or value["schema"] != "ceratops-check-summary.v1"
            or not isinstance(value["checks"], list)):
        raise ValueError("Check summary has incomplete fields.")
    if requested_check is not None:
        # Different runners can own different input formats in one summary.
        # Inspect only the requested command and the children it recorded.
        groups = value.get("inputGroups", {})
        requested = []
        for check in value["checks"]:
            if not isinstance(check, dict) or check.get("kind") != "repository-check":
                continue
            key = check.get("inputGroup")
            inputs = groups.get(key, {}) if isinstance(groups, dict) and isinstance(key, str) else {}
            arguments = inputs.get("arguments") if isinstance(inputs, dict) else None
            if (arguments == requested_check["arguments"]
                    or (not isinstance(arguments, list) and check.get("id") == requested_check["group"])):
                children = check.get("children", [])
                if (not isinstance(check.get("id"), str) or not isinstance(children, list)
                        or any(not isinstance(child, dict) or not isinstance(child.get("id"), str)
                               or child.get("kind") is not None and not isinstance(child["kind"], str)
                               for child in children)):
                    raise ValueError("The requested check has malformed child identities.")
                requested.append(check)
        included = {(check.get("kind"), check.get("id")) for check in requested}
        included.update((child.get("kind"), child.get("id"))
                        for check in requested for child in check.get("children", []) if isinstance(child, dict))
        value["checks"] = [check for check in value["checks"] if isinstance(check, dict)
                           and isinstance(check.get("id"), str)
                           and (check.get("kind") is None or isinstance(check["kind"], str))
                           and (check.get("kind"), check.get("id")) in included]
        for table_name, fields in (("inputGroups", ("inputGroup", "applicableInputGroup", "comparisonInputGroup")),
                                   ("checkGroups", ("checkGroup", "comparisonCheckGroup"))):
            if any(not isinstance(check[field], str) for check in value["checks"] for field in fields if field in check):
                raise ValueError("The requested check has malformed input references.")
            referenced = {check[field] for check in value["checks"] for field in fields if field in check}
            table = value.get(table_name, {})
            value[table_name] = {key: facts for key, facts in table.items() if key in referenced} if isinstance(table, dict) else table
    errors = list(_operation_result_validator("checkSummary").iter_errors(value))
    if errors:
        raise ValueError("Check summary fields differ from the result contract: " + errors[0].message)
    for name in ("inputGroups", "checkGroups"):
        table = value[name]
        if not isinstance(table, dict):
            raise ValueError("Check summary input table is missing.")
        for identity, facts in table.items():
            digest = hashlib.sha256(json.dumps(facts, sort_keys=True, ensure_ascii=True,
                                               separators=(",", ":"), allow_nan=False).encode()).hexdigest()
            if identity != digest or not isinstance(facts, dict):
                raise ValueError("Check summary input hash differs from its facts.")
    identities = set()
    for check in value["checks"]:
        if (not isinstance(check, dict) or not isinstance(check.get("id"), str)
                or not isinstance(check.get("status"), str)
                or ("required" in check and type(check["required"]) is not bool)):
            raise ValueError("Check summary outcome is incomplete.")
        identity = (check.get("kind"), check["id"])
        if identity in identities:
            raise ValueError("Check summary repeats one check.")
        identities.add(identity)
        for field, table in (("inputGroup", "inputGroups"), ("checkGroup", "checkGroups"),
                             ("applicableInputGroup", "inputGroups"), ("comparisonInputGroup", "inputGroups"),
                             ("comparisonCheckGroup", "checkGroups")):
            if field in check and check[field] not in value[table]:
                raise ValueError("Check summary names an absent input group.")
    return value


def build_qualification(version: str) -> str:
    """Use the existing PEP 440 version format, not tag-name substring guesses."""
    from packaging.version import Version

    parsed = Version(version)
    if parsed.dev is not None:
        return "alpha"
    return {"a": "alpha", "b": "beta", "rc": "rc"}[parsed.pre[0]] if parsed.pre else "final"


def _result_git(
    root: pathlib.Path, *arguments: str, missing: bool = False, stdin: bytes | None = None,
) -> bytes:
    command = ["git", "-C", str(root), *arguments]
    try:
        result = subprocess.run(command, cwd=root, input=stdin, capture_output=True, check=False)
    except OSError as exc:
        result = None
        cause = str(exc)
    else:
        assert result is not None
        if result.returncode == 0:
            return result.stdout
        if missing and result.returncode == 1:
            return b""
        cause = "Git could not complete the result-record command."
    details = json.dumps({
        "operation": "git-result-record", "target": str(root), "command": command,
        "python_runtime": sys.executable, "cwd": str(root),
        "exit_status": result.returncode if result is not None else None,
        "cause": cause,
        "stdout": (result.stdout.decode("utf-8", "replace") or "<empty>") if result is not None else "<unavailable: launch failed>",
        "stderr": (result.stderr.decode("utf-8", "replace") or "<empty>") if result is not None else "<unavailable: launch failed>",
    })
    for name, value in os.environ.items():
        if len(value) >= 4 and any(word in name.upper() for word in ("TOKEN", "PASSWORD", "SECRET", "API_KEY")):
            details = details.replace(value, "<redacted>")
    raise ValueError(details)


def commit_check_summary(
    root: pathlib.Path, source_commit: str, summary: Mapping[str, Any], *, message: str,
) -> str:
    """Create a results-only child of the accepted source, leaving refs to the caller.

    Git writes the new trees from the returned blob ID and the unchanged entries
    in the source tree. An interrupted write leaves the checkout untouched.
    """
    from retain_check_results import canonical

    raw = canonical(summary)
    if len(raw) > CHECK_SUMMARY_BYTES:
        raise ValueError("Repository check summary exceeds its 16 MiB size limit.")
    blob = _result_git(root, "hash-object", "-w", "--stdin", stdin=raw).strip()
    entry = b"100644 blob " + blob
    tree = source_commit
    parents: list[tuple[bytes, list[bytes]]] = []
    parts = REPOSITORY_CHECK_SUMMARY_PATH.encode().split(b"/")
    for depth, name in enumerate(parts):
        listing = _result_git(root, "ls-tree", "-z", tree) if tree else b""
        siblings = []
        tree = ""
        for row in listing.split(b"\0")[:-1]:
            metadata, _, filename = row.partition(b"\t")
            if filename != name:
                siblings.append(row)
                continue
            mode, _, oid = metadata.split()
            if depth == len(parts) - 1:
                if mode not in {b"100644", b"100755"}:
                    raise ValueError("The committed check summary path must be a regular file.")
                if metadata == entry:
                    return source_commit
            elif mode == b"040000":
                tree = oid.decode("ascii")
            else:
                raise ValueError("The committed check summary parent must be a directory.")
        parents.append((name, siblings))
    for name, siblings in reversed(parents):
        contents = b"\0".join([*siblings, entry + b"\t" + name, b""])
        oid = _result_git(root, "mktree", "-z", stdin=contents).strip()
        entry = b"040000 tree " + oid
    return _result_git(
        root, "commit-tree", "--no-gpg-sign", oid.decode("ascii"), "-p", source_commit, "-m", message,
    ).decode("ascii").strip()


def _build_blob(root: pathlib.Path, commit: str, path: str, limit: int, *, missing: bool = False) -> bytes:
    """Only literal regular Git files can supply committed reuse facts."""
    if ("\\" in path or path.startswith("/") or ":" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))):
        raise ValueError("Build record path must be repository-relative.")
    entry = _result_git(root, "ls-tree", "-z", commit, "--", f":(literal){path}")
    if not entry and missing:
        return b""
    metadata, separator, actual = entry.rstrip(b"\0").partition(b"\t")
    fields = metadata.split()
    if (not separator or actual != path.encode() or len(fields) != 3
            or fields[0] not in {b"100644", b"100755"} or fields[1] != b"blob"):
        raise ValueError("Build history requires a regular committed file: " + path)
    oid = fields[2].decode("ascii")
    if int(_result_git(root, "cat-file", "-s", oid)) > limit:
        raise ValueError("Committed build record exceeds its size limit.")
    return _result_git(root, "cat-file", "blob", oid)


def read_build_check_summary(root: pathlib.Path, tag: str, receipt_path: str,
                           *, revision: str = "HEAD",
                           requested_check: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Bind the committed receipt to the exact receipt and summary at its tag."""
    _result_git(root, "check-ref-format", "refs/tags/" + tag)
    commit = _result_git(root, "rev-parse", "--verify", "--end-of-options",
                        f"refs/tags/{tag}^{{commit}}").decode().strip()
    raw = _build_blob(root, revision, receipt_path, 1024 * 1024)
    receipt = parse_committed_build_receipt(raw).value
    identity = receipt["identity"]
    expected_tag = receipt_storage_key(identity) + "/" + identity["version"]
    expected_paths = _expected_build_receipt_paths(identity)
    if (receipt.get("schema") != COMMITTED_BUILD_RECEIPT_SCHEMA or receipt.get("status") != "passed"
            or receipt_path not in expected_paths
            or tag != expected_tag or receipt.get("tag", tag) != tag):
        raise ValueError("Build tag, identity and committed receipt path disagree.")
    recorded_path = receipt["receiptPath"]
    if ((revision, receipt_path) != (commit, recorded_path)
            and _build_blob(root, commit, recorded_path, 1024 * 1024) != raw):
        raise ValueError("Checkout receipt differs from the exact tagged receipt.")
    summary = {"schema": "ceratops-check-summary.v1", "inputGroups": {}, "checkGroups": {}, "checks": []}
    reference = receipt.get("checkSummary")
    if reference is not None:
        expected = str(pathlib.PurePosixPath(recorded_path).with_name("check_summary.json"))
        if (receipt.get("tag") != tag or reference.get("root") != "git"
                or reference.get("path") != expected
                or expected not in receipt["committedResultPaths"]):
            raise ValueError("Build receipt has an invalid check-summary link.")
        content = _build_blob(root, commit, expected, 16 * 1024 * 1024)
        if len(content) != reference["size"] or hashlib.sha256(content).hexdigest() != reference["sha256"]:
            raise ValueError("Committed check summary differs from its receipt.")
        summary = parse_check_summary(content, requested_check=requested_check)
    return {"tag": tag, "commit": commit, "receiptPath": recorded_path,
            "receipt": receipt, "summary": summary}


def select_build_check_summaries(
    root: pathlib.Path, *, qualification_level: str = "alpha",
    unit: str | None = None, target: str | None = None,
    requested_check: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Read the newest eligible build per target from tags in HEAD's history."""
    from packaging.version import InvalidVersion, Version

    levels = ("alpha", "beta", "rc", "final")
    minimum = levels.index(qualification_level)
    head = _result_git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", missing=True).decode().strip()
    if not head:
        return []
    candidates: list[tuple[Version, str, str]] = []
    for tag in _result_git(root, "tag", "--merged", head).decode().splitlines():
        name, separator, version = tag.rpartition("/")
        if not separator or unit is not None and name != unit:
            continue
        try:
            parsed_version = Version(version)
        except InvalidVersion:
            continue
        if levels.index(build_qualification(version)) >= minimum:
            candidates.append((parsed_version, name, tag))

    chosen: dict[tuple[str, str], dict[str, Any]] = {}
    for _version, name, tag in sorted(candidates, reverse=True):
        prefix = ".ceratops/build/" + tag + "/"
        paths = _result_git(
            root, "ls-tree", "-r", "-z", "--name-only", head,
            "--", f":(literal){prefix.rstrip('/')}",
        ).decode().split("\0")
        for path in paths:
            parts = path.removeprefix(prefix).split("/")
            if not path.startswith(prefix) or parts[-1] != "build_receipt.json" or len(parts) > 2:
                continue
            if len(parts) == 2 and ((name, parts[0]) in chosen or target is not None and parts[0] != target):
                continue
            selected = read_build_check_summary(root, tag, path, revision=head, requested_check=requested_check)
            destination = selected["receipt"]["identity"]["target"]
            if target is None or destination == target:
                chosen.setdefault((name, destination), selected)
    return [chosen[key] for key in sorted(chosen)]


def read_artifact_receipt_chain(
    repository: pathlib.Path,
    *,
    artifact_receipt_path: pathlib.Path | None = None,
    expected: Mapping[str, Any] | None = None,
    tag: str | None = None,
    _bundle_root: pathlib.Path | None = None,
) -> CompletedArtifactSelection:
    """Verify a saved artifact -> Git C -> build receipt -> retained-file chain.

    Every selection requires the immutable unit/version tag, which is the
    completion barrier for direct-written multi-target storage. No mode searches
    for a latest version. Git-rooted files are read as blobs at final commit C,
    while store-rooted files are read below that receipt's exact version/target
    directory. Recorded results are returned without rerunning acceptance.
    """

    direct = artifact_receipt_path is not None
    selection = _validated_artifact_selection(
        expected,
        direct_receipt=direct,
        tag=tag,
    )
    try:
        repo, _ = _plain_path(
            pathlib.Path(repository), directory=True, label="Repository"
        )
        common = _git_common_directory(repo)
        store_root, _ = _plain_path(
            common / "ceratops" / "artifacts",
            directory=True,
            label="Artifact store",
        )
        tag_commit = _resolve_git_tag(repo, tag) if tag is not None else None
        if (
            tag_commit is not None
            and "finalCommit" in selection
            and tag_commit != selection["finalCommit"]
        ):
            raise StepResultError("Selected tag and completed operation disagree.")

        if artifact_receipt_path is not None:
            selected_path = pathlib.Path(artifact_receipt_path)
            if not selected_path.is_absolute():
                raise StepResultError("Explicit artifact receipt path must be absolute.")
        else:
            selected_path = _selected_artifact_receipt_path(store_root, selection)
        checked_path, _ = _plain_path(selected_path, label="Artifact receipt")
        if not checked_path.is_relative_to(store_root):
            raise StepResultError("Artifact receipt path escapes the artifact store.")
        loaded_artifact = read_artifact_receipt(checked_path)
        artifact = loaded_artifact.value
        locations = _artifact_receipt_locations(store_root, artifact["identity"])
        if _bundle_root is not None:
            member_key = receipt_storage_key(artifact["identity"])
            if not member_key.startswith("members/") or not _bundle_root.is_relative_to(store_root):
                raise StepResultError("Bundle member copy is outside the managed artifact store.")
            locations += (_bundle_root / member_key / artifact["identity"]["version"] /
                          artifact["identity"]["target"] / "artifact-receipt.json",)
        if checked_path not in locations:
            raise StepResultError(
                "Artifact receipt location does not match its recorded identity."
            )
        required_tag = (
            f"{receipt_storage_key(artifact['identity'])}/{artifact['identity']['version']}"
        )
        if tag is not None and tag != required_tag:
            raise StepResultError("The selected tag does not match the artifact version.")
        if tag_commit is None:
            tag_commit = _resolve_git_tag(repo, required_tag)

        for field in ARTIFACT_IDENTITY_FIELDS:
            if field in selection and artifact["identity"][field] != selection[field]:
                raise StepResultError(f"Artifact receipt identity mismatch: {field}")
        if (
            "finalCommit" in selection
            and artifact["finalCommit"] != selection["finalCommit"]
        ):
            raise StepResultError("Artifact receipt final commit mismatch.")
        if "acceptance" in selection and artifact["acceptance"] != selection["acceptance"]:
            raise StepResultError("Artifact receipt acceptance mismatch.")
        if tag_commit is not None and artifact["finalCommit"] != tag_commit:
            raise StepResultError("Artifact receipt and selected tag mismatch.")

        link = artifact["buildReceipt"]
        raw_build = _read_git_record(
            repo,
            artifact["finalCommit"],
            link,
            capture=True,
        )
        if raw_build is None:
            raise StepResultError("Committed build receipt bytes were not captured.")
        loaded_build = parse_committed_build_receipt(raw_build)
        build = loaded_build.value
        if build["receiptPath"] != link["path"]:
            raise StepResultError("Committed build receipt path link is inconsistent.")
        if build["identity"] != artifact["identity"]:
            raise StepResultError("Saved receipt identities do not match.")
        if build["acceptance"] != artifact["acceptance"]:
            raise StepResultError("Saved receipt acceptance identities do not match.")
        recorded_artifacts = {str(item["path"]) for item in build["artifacts"]}
        if recorded_artifacts != set(artifact["artifactPaths"]):
            raise StepResultError("Artifact receipt paths do not match the build receipt.")

        members = []
        for member in build.get("members", []):
            member_key = receipt_storage_key(member["identity"])
            copy_root = checked_path.parent / member_key / member["identity"]["version"] / member["identity"]["target"]
            child = read_artifact_receipt_chain(
                repo, tag=member["tag"], expected=member["identity"],
                artifact_receipt_path=copy_root / "artifact-receipt.json" if copy_root.exists() else None,
                _bundle_root=checked_path.parent if copy_root.exists() else None)
            if (child.build_receipt.sha256 != member["buildReceipt"]["sha256"]
                    or child.build_receipt.value["artifacts"] != member["artifacts"]
                    or child.build_receipt.value["dependencies"] != member["dependencies"]):
                raise StepResultError("Bundle member differs from its recorded receipt.")
            members.append(child)
        artifacts, dependencies, supporting, git_files = _verify_receipt_inventory(
            repo,
            checked_path.parent,
            artifact["finalCommit"],
            build,
        )
        recorded_acceptance = {
            "identity": deepcopy(build["acceptance"]),
            "requiredChecks": deepcopy(build["requiredChecks"]),
            "sourceChecks": deepcopy(build["sourceChecks"]),
            "artifactTests": deepcopy(build["artifactTests"]),
        }
        return CompletedArtifactSelection(
            receipt_path=checked_path,
            identity=deepcopy(artifact["identity"]),
            final_commit=str(artifact["finalCommit"]),
            artifacts=artifacts,
            dependencies=dependencies,
            supporting_files=supporting,
            git_files=git_files,
            recorded_acceptance=recorded_acceptance,
            artifact_receipt=loaded_artifact,
            build_receipt=loaded_build,
            installation_artifact=(artifacts[next(
                index for index, record in enumerate(build["artifacts"])
                if record["path"] == build["installationArtifactPath"]
            )] if "installationArtifactPath" in build else None),
            members=tuple(members),
        )
    except StepResultError:
        raise
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise StepResultError(f"Cannot consume artifact receipt chain: {exc}"[:1024]) from exc
