"""One deployment engine shared by bootstrap, CLI, and MCP.

Only locally registered, hash-selected wheel sets may execute. A package's
fixed readiness entry point is trusted release code, not a sandbox. The local
registry is a development capability and must never be exposed to Forms.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
import zipfile
from dataclasses import dataclass
from email.parser import BytesParser
from pathlib import Path, PurePosixPath
from typing import Any, TextIO

from . import MCP_SERVER_NAME, __version__
from .contracts import (
    DeploymentError,
    active,
    deployment_check,
    digest,
    manifest,
    published_tool_input_schemas,
    read_json,
    registry,
    token,
)
from .storage import INSTALL_ROOT, Layout


def child_environment(layout: Layout, temporary: Path) -> dict[str, str]:
    """Isolate child settings and keep uv cache inside caller-owned scratch.

    Installations use copies, so deleting scratch never invalidates an accepted
    environment. The package or deployment owner removes scratch on exit.
    """
    env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC"}}
    env.update({
        "PATH": str(Path(sys.executable).parent),
        "USERPROFILE": str(Path.home()),
        "TEMP": str(temporary), "TMP": str(temporary),
        "UV_CACHE_DIR": str(temporary / "uv-cache"),
        "UV_PYTHON_DOWNLOADS": "never", "UV_NO_CONFIG": "1",
        "UV_LINK_MODE": "copy", "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


def run(command: list[str], *, cwd: Path, env: dict[str, str], timeout: int = 120) -> str:
    try:
        result = subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=timeout, check=False,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DeploymentError(command_failure(command, cwd, env, exc=exc)) from exc
    if result.returncode:
        raise DeploymentError(command_failure(command, cwd, env, result=result))
    return result.stdout


def command_failure(command: list[str], cwd: Path, env: dict[str, str], *,
                    result: subprocess.CompletedProcess | None = None,
                    exc: OSError | subprocess.TimeoutExpired | None = None) -> str:
    """Keep complete child failure evidence while removing supplied secrets."""
    secret_flag = re.compile(r"--?(?:token|password|secret|api[-_]?key|authorization)$", re.IGNORECASE)
    secrets = [value for name, value in env.items()
               if len(value) >= 4 and re.search(r"token|password|secret|credential|api.?key", name, re.IGNORECASE)]
    secrets.extend(command[index + 1] for index, item in enumerate(command[:-1]) if secret_flag.fullmatch(item))

    def redact(value: Any, absent: str) -> str:
        if value is None or value == "" or value == b"":
            return absent
        text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)
        for secret in secrets:
            if secret:
                text = text.replace(secret, "<redacted>")
        text = re.sub(r"(https?://)[^/@\s]+:[^/@\s]+@", r"\1<redacted>@", text)
        return re.sub(r"(?i)((?:token|password|secret|api[-_]?key)\s*[=:]\s*)[^\s\"',]+", r"\1<redacted>", text)

    stdout = result.stdout if result is not None else getattr(exc, "stdout", None)
    stderr = result.stderr if result is not None else getattr(exc, "stderr", None)
    return json.dumps({
        "operation": "candidate-command", "target": str(cwd),
        "runtime": redact(command[0], "<no runtime>"),
        "invocation": [redact(item, "") for item in command],
        "exit_status": result.returncode if result is not None else (
            "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "not_started"
        ),
        "error": redact(exc, "<no exception>"),
        "stdout": redact(stdout, "<no stdout>"),
        "stderr": redact(stderr, "<no stderr>"),
    }, ensure_ascii=False)


@dataclass(frozen=True)
class Runtime:
    """Validated existing global prerequisites; deployment never provisions them."""

    python: Path
    uv: Path
    python_version: str
    uv_version: str


def global_runtime(target: Path | dict[str, str]) -> Runtime:
    """Select an existing global interpreter for a project or a checked wheel set.

    uv reads the source project's Python request. With only registered artifacts
    there is no checkout to consult, so match the installed interpreters uv
    reports against every wheel's Python requirements and compatibility tags.
    """
    if os.name != "nt":
        raise DeploymentError("deployment supports Windows x64")
    selected_uv = shutil.which("uv")
    if selected_uv is None:
        raise DeploymentError("install global uv 0.12.10 or newer 0.12.x first")
    uv = Path(selected_uv).resolve()
    if not uv.is_file() or uv.is_relative_to(INSTALL_ROOT.resolve()):
        raise DeploymentError("uv must be a global installation outside the MCP server store")
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("PYTHON", "PIP_", "UV_", "VIRTUAL_ENV", "CONDA_PREFIX"))}
    output = run([str(uv), "--version"], cwd=uv.parent, env=env, timeout=15)
    match = re.match(r"uv (0\.12\.([0-9]+))(?:\s|$)", output)
    if match is None or int(match[2]) < 10:
        raise DeploymentError("global uv must be 0.12.10 or a newer 0.12.x release")

    flags = ["--no-python-downloads", "--offline", "--no-config"]
    if isinstance(target, Path):
        executable = run([str(uv), "python", "find", "--system", *flags],
                         cwd=target, env=env, timeout=15).strip()
    else:
        # The first manager bootstrap imports this module before its locked
        # packaging library is available. Only wheel deployment needs it here.
        from packaging.specifiers import SpecifierSet
        from packaging.tags import compatible_tags, cpython_tags
        from packaging.utils import parse_wheel_filename

        requirements = SpecifierSet(",".join(value for value in target.values() if value))
        wheels = [parse_wheel_filename(name)[3] for name in target]
        installed = run([str(uv), "python", "list", "--only-installed", "--output-format", "json", *flags],
                        cwd=uv.parent, env=env, timeout=15)
        for candidate in json.loads(installed):
            if (candidate["implementation"] != "cpython" or candidate["arch"] != "x86_64"
                    or candidate["os"] != "windows" or candidate["variant"] != "default"
                    or candidate["version"] not in requirements):
                continue
            parts = candidate["version_parts"]
            minor = (parts["major"], parts["minor"])
            abi = f"cp{minor[0]}{minor[1]}"
            tags = set(cpython_tags(minor, [abi], ["win_amd64"]))
            tags.update(compatible_tags(minor, abi, ["win_amd64"]))
            if all(tags.intersection(wheel) for wheel in wheels):
                executable = candidate["path"]
                break
        else:
            raise DeploymentError(f"no installed Windows x64 CPython matches the locked wheels ({requirements})")

    python = Path(executable).resolve()
    if not Path(executable).is_absolute() or not python.is_file() or python.is_relative_to(INSTALL_ROOT.resolve()):
        raise DeploymentError("Python must be a global installation outside the MCP server store")
    probe = ("import json,sys,sysconfig; print(json.dumps([sys.implementation.name,"
             "list(sys.version_info[:3]),sysconfig.get_platform(),sys.prefix == sys.base_prefix]))")
    try:
        implementation, version, platform, system = json.loads(
            run([str(python), "-I", "-B", "-c", probe], cwd=python.parent, env=env, timeout=15)
        )
    except (TypeError, ValueError) as exc:
        raise DeploymentError("invalid global prerequisite probe") from exc
    if (implementation != "cpython" or platform != "win-amd64" or system is not True
            or not isinstance(version, list) or len(version) != 3 or any(type(part) is not int for part in version)):
        raise DeploymentError("global Python must be Windows x64 CPython")
    return Runtime(python, uv, ".".join(map(str, version)), match[1])


def wheel_metadata(path: Path) -> tuple[str, str, str]:
    """Reject unsafe archives before handing supported wheel installs to uv."""
    try:
        with zipfile.ZipFile(path) as archive:
            seen: set[str] = set()
            metadata = []
            size = 0
            for item in archive.infolist():
                name = item.orig_filename
                parts = PurePosixPath(name).parts
                if (not parts or name.startswith("/") or "\\" in name or ":" in name
                        or any(p in {".", ".."} or p.endswith((".", " ")) for p in parts)
                        or (item.external_attr >> 16) & 0o170000 == 0o120000
                        or name.casefold() in seen):
                    raise DeploymentError("unsafe wheel member")
                seen.add(name.casefold())
                size += item.file_size
                if size > 1_000_000_000 or len(seen) > 20000:
                    raise DeploymentError("wheel exceeds resource limits")
                if name.endswith(".dist-info/METADATA") and len(parts) == 2:
                    metadata.append(name)
            if len(metadata) != 1:
                raise DeploymentError("wheel must contain one distribution metadata record")
            data = BytesParser().parsebytes(archive.read(metadata[0]))
            # Wheel metadata uses packaging separator normalization, while MCP
            # server identities retain their exact spelling. Keep this
            # bootstrap path standard-library-only.
            return (re.sub(r"[-_.]+", "_", str(data["Name"]).lower()), str(data["Version"]),
                    str(data.get("Requires-Python", "")))
    except (OSError, zipfile.BadZipFile) as exc:
        raise DeploymentError("invalid wheel") from exc


async def _published_tool_schemas(
    executable: Path, module: str, candidate: Path, env: dict[str, str], errlog: TextIO
) -> dict[str, dict[str, Any]]:
    """Read the production server's actual MCP list_tools schemas over stdio."""

    # Keep these imports inside the short-lived probe child. Native SDK
    # dependencies must unload before the bootstrap library tree is removed.
    from mcp import ClientSession, StdioServerParameters, types
    from mcp.client.stdio import stdio_client

    parameters = StdioServerParameters(
        command=str(executable),
        args=["-I", "-B", "-m", module, "--mcp"],
        env=env,
        cwd=candidate,
    )
    published: dict[str, dict[str, Any]] = {}
    try:
        async with stdio_client(parameters, errlog=errlog) as streams:
            async with ClientSession(*streams, read_timeout_seconds=30) as session:
                await session.initialize()
                cursor = None
                for _ in range(256):
                    params = types.PaginatedRequestParams(cursor=cursor) if cursor else None
                    result = await session.list_tools(params=params)
                    for tool in result.tools:
                        if tool.name in published:
                            raise DeploymentError("duplicate published MCP tool name")
                        published[tool.name] = tool.input_schema
                    cursor = result.next_cursor
                    if cursor is None:
                        return published
    except DeploymentError:
        raise
    except Exception as exc:
        raise DeploymentError("MCP list_tools schema publication check failed") from exc
    raise DeploymentError("MCP list_tools pagination did not terminate")


def probe_published_tool_schemas(
    executable: Path, module: str, candidate: Path, env: dict[str, str]
) -> dict[str, dict[str, Any]]:
    """Run the MCP client in a child that releases native libraries on exit."""

    specification = importlib.util.find_spec("mcp")
    if specification is None or specification.origin is None:
        raise DeploymentError("MCP client dependency is unavailable for schema probe")
    dependency_root = Path(specification.origin).resolve().parent.parent
    package_root = Path(__file__).resolve().parents[1]
    probe_env = dict(env)
    probe_env["PYTHONPATH"] = os.pathsep.join(
        dict.fromkeys((str(package_root), str(dependency_root)))
    )
    output = run(
        [
            sys.executable,
            "-B",
            "-s",
            "-m",
            "ceratops_mcp_server_manager.engine",
            "--probe-list-tools",
            str(executable),
            module,
            str(candidate),
        ],
        cwd=candidate,
        env=probe_env,
        timeout=45,
    )
    try:
        published = json.loads(output)
    except json.JSONDecodeError as exc:
        raise DeploymentError("invalid MCP list_tools schema probe response") from exc
    if (
        not isinstance(published, dict)
        or not all(
            isinstance(name, str) and isinstance(schema_value, dict)
            for name, schema_value in published.items()
        )
    ):
        raise DeploymentError("invalid MCP list_tools schema probe response")
    return published


def _schema_probe_main(arguments: list[str]) -> int:
    """Own one child-only MCP probe and emit its structured result."""

    if len(arguments) != 4 or arguments[0] != "--probe-list-tools":
        print("invalid internal schema probe invocation", file=sys.stderr)
        return 2
    executable = Path(arguments[1])
    candidate = Path(arguments[3])
    if not executable.is_file() or not candidate.is_dir():
        print("invalid internal schema probe paths", file=sys.stderr)
        return 2
    try:
        # Open and close the synchronous stream outside the event loop. Its
        # lifetime encloses the complete probe, including failure/cancellation.
        with open(os.devnull, "w", encoding="utf-8") as errlog:
            published = asyncio.run(
                _published_tool_schemas(
                    executable, arguments[2], candidate, dict(os.environ), errlog,
                )
            )
    except (DeploymentError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(published, sort_keys=True, separators=(",", ":")))
    return 0


def preflight_release(
    layout: Layout,
    release: dict[str, Any],
    wheel_paths: list[Path],
    candidate: Path,
    runtime: Runtime | None = None,
) -> None:
    """Install and readiness-check one exact wheel set in an empty candidate.

    The caller owns candidate cleanup. Packaging supplies a disposable staging
    candidate before registry mutation; deployment supplies the final candidate
    and commits it only after this function succeeds.
    """

    if not candidate.is_dir() or any(candidate.iterdir()):
        raise DeploymentError("candidate environment must start as an empty directory")
    expected = {wheel["filename"]: wheel for wheel in release["wheels"]}
    supplied = {path.name: path for path in wheel_paths}
    if len(supplied) != len(wheel_paths) or set(supplied) != set(expected):
        raise DeploymentError("candidate wheel set does not match release manifest")
    requirements: list[str] = []
    distributions: dict[str, str] = {}
    wheel_requirements: dict[str, str] = {}
    for filename in sorted(expected):
        wheel = expected[filename]
        path = supplied[filename]
        if not path.is_file() or digest(path) != wheel["sha256"]:
            raise DeploymentError("wheel digest mismatch")
        name, wheel_version, wheel_requirements[filename] = wheel_metadata(path)
        if name in distributions:
            raise DeploymentError("duplicate distribution in release")
        distributions[name] = wheel_version
        requirements.append(f"{path.resolve().as_uri()} --hash=sha256:{wheel['sha256']}")
    identity = release["mcp_server_id"]
    version = release["version"]
    if distributions.get(release["distribution"].replace("-", "_")) != version:
        raise DeploymentError("MCP server distribution version mismatch")

    if runtime is None:
        runtime = global_runtime(wheel_requirements)
    temporary = candidate / "tmp"
    temporary.mkdir()
    env = child_environment(layout, temporary)
    lock = candidate / "requirements.txt"
    lock.write_text("\n".join(requirements) + "\n", encoding="utf-8")
    environment = candidate / "environment"
    run(
        [
            str(runtime.uv),
            "venv",
            "--no-config",
            "--python",
            str(runtime.python),
            str(environment),
        ],
        cwd=candidate,
        env=env,
    )
    executable = environment / "Scripts" / "python.exe"
    run(
        [
            str(runtime.uv),
            "pip",
            "sync",
            "--python",
            str(executable),
            "--no-config",
            "--no-index",
            "--require-hashes",
            "--only-binary",
            ":all:",
            str(lock),
        ],
        cwd=candidate,
        env=env,
    )
    run(
        [
            str(runtime.uv),
            "pip",
            "check",
            "--python",
            str(executable),
            "--no-config",
        ],
        cwd=candidate,
        env=env,
    )
    output = run(
        [
            str(executable),
            "-I",
            "-B",
            "-m",
            release["module"],
            "--deployment-check",
        ],
        cwd=candidate,
        env=env,
        timeout=30,
    )
    try:
        ready = json.loads(output)
    except json.JSONDecodeError as exc:
        raise DeploymentError("invalid readiness response") from exc
    canonical = deployment_check(
        ready, identity, version, manifest_schema=release["schema"]
    )
    if canonical is not None:
        published = probe_published_tool_schemas(
            executable, release["module"], candidate, env
        )
        published_tool_input_schemas(canonical, published)


class Engine:
    def __init__(self) -> None:
        self.layout = Layout()
        self.running_version = __version__ if __version__ != "source" else None

    def selected(self, identity: str) -> dict[str, Any] | None:
        token(identity)
        layout = Layout(identity)
        path = layout.path("current.json")
        if not path.exists():
            return None
        value = active(read_json(path), identity)
        directory = layout.path("versions", value["version"], value["instance"])
        if not directory.is_dir():
            raise DeploymentError("selected installation is missing")
        if not layout.path("versions", value["version"], value["instance"], "environment", "Scripts", "python.exe").is_file():
            raise DeploymentError("selected installation interpreter is missing")
        receipt = active(read_json(layout.path("versions", value["version"], value["instance"], "receipt.json")), identity)
        if receipt != value:
            raise DeploymentError("selected installation receipt mismatch")
        return value

    def versions(self, mcp_server_name: str = MCP_SERVER_NAME) -> dict[str, Any]:
        """Inspect registry selections without launching an MCP server."""
        token(mcp_server_name)
        selected = self.selected(mcp_server_name)
        registry_path = Layout(mcp_server_name).path("registry.json")
        catalog = registry(read_json(registry_path), mcp_server_name) if registry_path.exists() else {"versions": {}}
        available = sorted(catalog["versions"], key=lambda v: tuple(map(int, v.split("."))))
        installed = selected["version"] if selected else None
        running = self.running_version if mcp_server_name == MCP_SERVER_NAME else None
        return {"mcp_server_name": mcp_server_name, "installed_version": installed,
                "running_version": running, "available_versions": available,
                "manifest_sha256": selected["manifest_sha256"] if selected else None,
                "reconnection_required": bool(running and installed and running != installed)}

    def install(self, mcp_server_name: str, version: str) -> dict[str, Any]:
        return self._deploy(mcp_server_name, version, require_installed=False)

    def update(self, mcp_server_name: str, version: str) -> dict[str, Any]:
        return self._deploy(mcp_server_name, version, require_installed=True)

    def refresh_launcher(self, mcp_server_name: str) -> dict[str, Any]:
        """Refresh one installed server's launcher without replacing its version.

        The server's deployment lock excludes a concurrent install or update.
        A missing or incomplete selection is rejected before writing launcher
        files. Repeating the call repairs a partial two-file refresh.
        """
        token(mcp_server_name)
        layout = Layout(mcp_server_name)
        if not layout.path("current.json").is_file():
            raise DeploymentError("launcher refresh requires an installed MCP server")
        with layout.lock("deployment"):
            selection = self.selected(mcp_server_name)
            if selection is None:
                raise DeploymentError("launcher refresh requires an installed MCP server")
            changed = layout.install_launcher()
            maintenance = layout.maintain()
        return {
            "mcp_server_name": mcp_server_name,
            "installed_version": selection["version"],
            "launcher_updated": changed,
            "maintenance": maintenance,
        }

    def _deploy(self, mcp_server_name: str, version: str, *, require_installed: bool) -> dict[str, Any]:
        token(mcp_server_name)
        token(version, "version")
        layout = Layout(mcp_server_name)
        with layout.lock("deployment"):
            previous = self.selected(mcp_server_name)
            if require_installed and previous is None:
                raise DeploymentError(
                    "update requires an installed MCP server; use install first"
                )
            catalog = registry(read_json(layout.path("registry.json")), mcp_server_name)
            sha256 = catalog["versions"].get(version)
            if sha256 is None:
                raise DeploymentError("exact MCP server version is not registered")
            initial_maintenance = layout.maintain(protected_artifacts={(version, sha256)})
            if previous is not None and (previous["version"], previous["manifest_sha256"]) == (version, sha256):
                # Immutable accepted work is reused; a fresh call repairs only
                # launcher and retention state instead of rebuilding it.
                layout.install_launcher()
                return self._deployment_outcome(mcp_server_name, version, sha256, initial_maintenance)
            manifest_path = layout.path("artifacts", version, sha256, "manifest.json")
            if digest(manifest_path) != sha256:
                raise DeploymentError("manifest digest mismatch")
            release = manifest(read_json(manifest_path))
            if (release["mcp_server_id"], release["version"]) != (mcp_server_name, version):
                raise DeploymentError("release selection mismatch")
            if mcp_server_name == MCP_SERVER_NAME and (release["module"], release["distribution"]) != ("ceratops_mcp_server_manager", MCP_SERVER_NAME):
                raise DeploymentError("manager entry point is fixed")
            wheel_paths: list[Path] = []
            for wheel in release["wheels"]:
                path = layout.path("artifacts", version, sha256, wheel["filename"])
                wheel_paths.append(path)
            instance = uuid.uuid4().hex
            candidate = layout.directory("versions", version, instance)
            selection = {"schema": 1, "mcp_server_id": mcp_server_name, "version": version, "manifest_sha256": sha256,
                         "instance": instance, "module": release["module"]}
            committed = False
            try:
                preflight_release(layout, release, wheel_paths, candidate)
                layout.remove_scratch(candidate / "tmp")
                layout.atomic_json(candidate / "receipt.json", selection)
                layout.install_launcher()
                layout.atomic_json(layout.path("current.json"), selection)
                committed = True
            finally:
                if not committed:
                    # An interruption can occur after atomic replacement took
                    # effect. Inspect the target before retiring the candidate.
                    try:
                        published = read_json(layout.path("current.json")) if layout.path("current.json").exists() else None
                    except (DeploymentError, OSError, ValueError):
                        published = selection  # Unknown selection must keep its possible environment.
                    if published != selection:
                        layout.remove_candidate(candidate)
            # Cleanup failure does not turn a completed activation into a failed
            # install. Return the debt so a normal fresh call can finish it.
            try:
                maintenance = layout.maintain(selected=selection)
            except (DeploymentError, OSError, ValueError, KeyError) as exc:
                maintenance = {"removed": [], "deferred": [str(layout.root)],
                               "errors": [f"maintain installation {layout.root}: {exc}"]}
            maintenance["removed"] = initial_maintenance["removed"] + maintenance["removed"]
            return self._deployment_outcome(mcp_server_name, version, sha256, maintenance)

    def _deployment_outcome(self, name: str, version: str, sha256: str,
                            maintenance: dict[str, list[str]]) -> dict[str, Any]:
        running = self.running_version if name == MCP_SERVER_NAME else None
        return {"mcp_server_name": name, "installed_version": version, "running_version": running,
                "manifest_sha256": sha256, "reconnection_required": bool(running and running != version),
                "maintenance": maintenance}


if __name__ == "__main__":
    raise SystemExit(_schema_probe_main(sys.argv[1:]))
