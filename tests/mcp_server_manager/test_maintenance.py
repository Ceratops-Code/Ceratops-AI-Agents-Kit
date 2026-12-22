"""Validate source packaging and deployment contracts without network access."""

import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tomllib
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.mcp_server_manager.test_engine import (
    cli,
    contracts,
    engine_module,
    make_release,
    storage,
)
from tests.mcp_server_manager.test_engine import (
    deployment as deployment,
)

ROOT = Path(__file__).resolve().parents[2]
package_module = importlib.import_module("ceratops_mcp_server_manager.packaging")
RUN_COMMAND = package_module.run


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / (name + ".py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_default_install_root_is_user_codex_mcp():
    assert storage.INSTALL_ROOT == Path.home() / ".codex" / "mcp"


def test_child_environment_retains_profile_for_user_owned_install_root(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "INSTALL_ROOT", tmp_path / "installed")
    environment = engine_module.child_environment(storage.Layout("fixture"), tmp_path / "temporary")
    probe = subprocess.run(
        [sys.executable, "-I", "-B", "-c", "from pathlib import Path; print(Path.home())"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    assert Path(probe.stdout.strip()) == Path.home()
    assert "HOME" not in environment
    assert Path(environment["UV_CACHE_DIR"]) == tmp_path / "temporary/uv-cache"
    assert environment["UV_LINK_MODE"] == "copy"
    assert not (tmp_path / "installed/fixture/cache").exists()


def test_legacy_catalog_import_rehydrates_without_copying_environments(
    deployment, tmp_path, monkeypatch
):
    """Import immutable inputs, then rebuild the old active selection."""
    legacy = tmp_path / "legacy"
    target = tmp_path / "current"
    legacy.mkdir()
    bundle = make_release(legacy, "1.0.0", mcp_server="fixture")
    manifest_sha256 = bundle.name
    selection = {
        "schema": 1,
        "mcp_server_id": "fixture",
        "version": "1.0.0",
        "manifest_sha256": manifest_sha256,
        "instance": "a" * 32,
        "module": "fixture",
    }
    server = legacy / "fixture"
    (server / "current.json").write_text(json.dumps(selection), encoding="utf-8")
    legacy_environment = (
        server
        / "versions"
        / "1.0.0"
        / selection["instance"]
        / "environment"
    )
    legacy_environment.mkdir(parents=True)
    (legacy_environment / "legacy-marker.txt").write_text("do not copy")
    monkeypatch.setattr(storage, "INSTALL_ROOT", target)
    engine = engine_module.Engine()
    module = load("deploy-mcp-server-manager")

    original_run = engine_module.run

    def legacy_readiness(command, **kwargs):
        response = original_run(command, **kwargs)
        if "--deployment-check" in command:
            value = json.loads(response)
            del value["tools"]
            return json.dumps(value)
        return response

    monkeypatch.setattr(engine_module, "run", legacy_readiness)
    monkeypatch.setattr(
        engine_module,
        "probe_published_tool_schemas",
        lambda *_args: pytest.fail("legacy release must not require a new schema probe"),
    )

    selections, imported = module.import_catalogs(legacy)
    assert imported == [
        {"mcp_server_name": "fixture", "available_versions": ["1.0.0"]}
    ]
    assert selections == [selection]
    assert (target / "fixture/registry.json").is_file()
    assert not (target / "fixture/current.json").exists()
    assert not (target / "fixture/versions").exists()

    rebuilt = module.rehydrate_selected(engine, selections)
    assert rebuilt[0]["status"] == "installed"
    assert engine.selected("fixture")["manifest_sha256"] == manifest_sha256
    assert not list(target.glob("**/legacy-marker.txt"))
    assert (legacy_environment / "legacy-marker.txt").read_text() == "do not copy"

    repeated_selections, repeated_import = module.import_catalogs(legacy)
    assert repeated_import == imported
    assert module.rehydrate_selected(engine, repeated_selections)[0]["status"] == "reused"


def test_legacy_catalog_import_rejects_tampering_before_writes(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy"
    target = tmp_path / "current"
    legacy.mkdir()
    bundle = make_release(legacy, "1.0.0", mcp_server="fixture")
    next(bundle.glob("*.whl")).write_bytes(b"tampered")
    monkeypatch.setattr(storage, "INSTALL_ROOT", target)
    module = load("deploy-mcp-server-manager")

    with pytest.raises(contracts.DeploymentError, match="wheel digest mismatch"):
        module.import_catalogs(legacy)
    assert not target.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Global runtime prerequisites require Windows")
@pytest.mark.parametrize("case", ["valid", "missing-python", "missing-uv", "private-runtime", "virtual-python", "wrong-arch", "old-uv", "invalid-probe"])
def test_deploy_completes_launchers_after_runtime_record(tmp_path, monkeypatch, case):
    """Validate the global Runtime record before provisioning either launcher."""
    module = load("deploy-mcp-server-manager")
    store = tmp_path / "installed"
    monkeypatch.setattr(storage, "INSTALL_ROOT", store)
    monkeypatch.setattr(engine_module, "INSTALL_ROOT", store)
    python_root = store / "private" if case == "private-runtime" else tmp_path / "global"
    python_root.mkdir(parents=True)
    python = python_root / "python.exe"
    if case != "missing-python":
        python.write_bytes(b"stub")
    uv = tmp_path / "uv.exe"
    uv.write_bytes(b"stub")
    monkeypatch.setattr(engine_module.shutil, "which", lambda command: None if case == "missing-uv" else str(uv))

    def probe(command, **kwargs):
        if "--version" in command:
            return "uv 0.12.9" if case == "old-uv" else "uv 0.12.10 (test)"
        if command[1:3] == ["python", "find"]:
            assert kwargs["cwd"] == module.SOURCE
            assert {"--system", "--no-python-downloads", "--offline"} <= set(command)
            return str(python)
        return "invalid" if case == "invalid-probe" else json.dumps(
            ["cpython", [3, 14, 7], "win32" if case == "wrong-arch" else "win-amd64", case != "virtual-python"]
        )

    monkeypatch.setattr(engine_module, "run", probe)
    layout = storage.Layout()
    if case != "valid":
        with pytest.raises(contracts.DeploymentError):
            module.global_runtime(module.SOURCE)
        assert not layout.root.exists()
        return
    runtime = module.global_runtime(module.SOURCE)
    assert runtime.python == python and runtime.uv == uv
    module.ensure_launchers(layout)
    assert layout.path("bin", "ceratops_mcp_server_manager.py").is_file()
    assert layout.path("bin", "ceratops_mcp_server_manager.cmd").is_file()
    layout.path("bin", "ceratops_mcp_server_manager.py").write_text("stale launcher")
    module.ensure_launchers(layout)
    assert layout.path("bin", "ceratops_mcp_server_manager.py").read_bytes() == (module.SOURCE / "launcher.py").read_bytes()


@pytest.fixture
def source_package(tmp_path, monkeypatch, request):
    """Provide reviewed source and an offline wheel builder; writes stay in tmp_path."""
    runtime_root = tmp_path / "installed"
    runtime_root.mkdir()
    monkeypatch.setattr(storage, "INSTALL_ROOT", runtime_root)
    seed = tmp_path / "seed"
    seed.mkdir()
    identity = getattr(request, "param", "fixture")
    bundle = make_release(seed, "1.0.0", mcp_server=identity)
    project = tmp_path / "reviewed source"
    project.mkdir()
    module = "ceratops_mcp_server_manager" if identity == "ceratops_mcp_server_manager" else "fixture"
    (project / "mcp-server.json").write_text(json.dumps({"schema": 2, "module": module}))
    (project / "pyproject.toml").write_text(f'[project]\nname="{identity}"\nversion="1.0.0"\n')
    (project / "pylock.toml").write_text('lock-version="1.0"\npackages=[]\n')
    runtime = engine_module.Runtime(tmp_path / "python.exe", tmp_path / "uv.exe", "3.14.7", "0.12.10")
    monkeypatch.setattr(package_module, "global_runtime", lambda source: runtime)
    calls = []

    def build(command, **kwargs):
        if command[0] == "git":
            return RUN_COMMAND(command, **kwargs)
        calls.append((command, kwargs))
        cache = Path(kwargs["env"]["UV_CACHE_DIR"])
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "dependency.bin").write_bytes(b"unpacked wheel")
        if command[1] == "lock":
            return ""
        if "compile" in command:
            (project / "pylock.toml").write_text('lock-version="1.0"\npackages=[]\n')
            return ""
        if "export" in command:
            destination = Path(command[command.index("--output-file") + 1])
            destination.write_text('lock-version="1.0"\npackages=[]\n')
            return ""
        destination = Path(command[command.index("--out-dir") + 1])
        source = next(bundle.glob("*.whl"))
        (destination / source.name).write_bytes(source.read_bytes())
        return ""

    monkeypatch.setattr(package_module, "run", build)
    # Packaging tests isolate build/registry behavior; engine tests exercise the
    # shared installer/readiness implementation with simulated candidate runs.
    monkeypatch.setattr(package_module, "preflight_release", lambda *_args: None)
    return project, runtime_root, calls


def test_packaging_refuses_changed_version_and_publishes_atomically(source_package):
    project, runtime_root, _ = source_package
    make_release(runtime_root, "1.0.0")
    with pytest.raises(contracts.DeploymentError, match="another artifact"):
        package_module.package(project)
    registry_path = runtime_root / "fixture/registry.json"
    registry_path.write_text('{"schema":1,"mcp_server_id":"fixture","versions":{}}')
    result = package_module.package(project)
    assert json.loads(registry_path.read_text())["versions"]["1.0.0"] == result["manifest_sha256"]
    artifact = runtime_root / "fixture/artifacts/1.0.0" / result["manifest_sha256"]
    assert artifact.is_dir() and not (artifact.parent / ".publish").exists()
    if sys.platform == "win32":
        import win32security

        for path in [artifact, *artifact.iterdir()]:
            descriptor = win32security.GetNamedSecurityInfo(
                str(path), win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION
            )
            control, _ = descriptor.GetSecurityDescriptorControl()
            assert not control & win32security.SE_DACL_PROTECTED
            acl = descriptor.GetSecurityDescriptorDacl()
            assert any(
                acl.GetAce(index)[0][1] & win32security.INHERITED_ACE
                for index in range(acl.GetAceCount())
            )
    assert not list((runtime_root / "fixture/staging").iterdir())
    assert package_module.package(project) == result
    assert not (runtime_root / "fixture/current.json").exists()


@pytest.mark.parametrize("minor", [14, 15])
@pytest.mark.parametrize("corrupt", [False, True])
def test_dependency_download_uses_five_minute_timeout_and_enforces_hash(
    source_package, tmp_path, monkeypatch, corrupt, minor
):
    """Slow connections get five minutes; downloaded bytes still require the lock hash."""
    project, runtime_root, calls = source_package
    runtime = engine_module.Runtime(tmp_path / f"python3{minor}.exe", tmp_path / "uv.exe", f"3.{minor}.3", "0.12.10")
    monkeypatch.setattr(package_module, "global_runtime", {project: runtime}.__getitem__)
    dependency_root = tmp_path / "dependency"
    dependency_root.mkdir()
    bundle = make_release(dependency_root, "1.0.0", mcp_server="locked_dependency")
    dependency_wheel = next(bundle.glob("*.whl"))
    dependency_wheel = dependency_wheel.rename(dependency_wheel.with_name(
        f"locked_dependency-1.0.0-cp3{minor}-cp3{minor}-win_amd64.whl"
    ))
    expected = dependency_wheel.read_bytes()
    url = f"https://files.pythonhosted.org/packages/{dependency_wheel.name}"
    (project / "pylock.toml").write_text(
        'lock-version="1.0"\n[[packages]]\n'
        'name="locked-dependency"\nversion="1.0.0"\n'
        f'marker="python_version == \'3.{minor}\'"\n'
        f'[[packages.wheels]]\nurl="{url}"\n'
        f'[packages.wheels.hashes]\nsha256="{contracts.digest(dependency_wheel)}"\n',
        encoding="utf-8",
    )
    requests = []

    def download(request_url, *, timeout):
        requests.append((request_url, timeout))
        response = io.BytesIO(b"corrupt archive" if corrupt else expected)
        response.url = url  # type: ignore[attr-defined]
        return response

    monkeypatch.setattr(package_module.urllib.request, "urlopen", download)
    if corrupt:
        with pytest.raises(contracts.DeploymentError, match="locked dependency digest mismatch"):
            package_module.package(project)
        assert not (runtime_root / "fixture/registry.json").exists()
    else:
        result = package_module.package(project)
        release_dir = runtime_root / "fixture/artifacts/1.0.0" / result["manifest_sha256"]
        release = json.loads((release_dir / "manifest.json").read_text())
        assert release["schema"] == 2
        assert {wheel["filename"] for wheel in release["wheels"]} == {
            "fixture-1.0.0-py3-none-any.whl", dependency_wheel.name
        }
        assert (release_dir / dependency_wheel.name).read_bytes() == expected
    assert requests == [(url, 300)]
    assert calls[0][0][calls[0][0].index("--python") + 1] == str(runtime.python)
    assert len(calls) == 1 and calls[0][0][1] == "build"
    assert not list((runtime_root / "fixture/staging").iterdir())


def test_package_preflight_failure_leaves_registry_and_artifacts_unchanged(
    source_package, monkeypatch
):
    project, runtime_root, _ = source_package
    server_root = runtime_root / "fixture"
    server_root.mkdir()
    registry_path = server_root / "registry.json"
    registry_path.write_text(
        '{"schema":1,"mcp_server_id":"fixture","versions":{}}',
        encoding="utf-8",
    )
    before = registry_path.read_bytes()

    def fail_preflight(*_args):
        raise contracts.DeploymentError("MCP server readiness failed")

    monkeypatch.setattr(package_module, "preflight_release", fail_preflight)
    with pytest.raises(contracts.DeploymentError, match="readiness failed"):
        package_module.package(project)

    assert registry_path.read_bytes() == before
    assert not (server_root / "artifacts").exists()
    assert not list((server_root / "staging").iterdir())


def test_shared_preflight_rejects_inexact_readiness_response(tmp_path, monkeypatch):
    release_root = tmp_path / "release"
    release_root.mkdir()
    bundle = make_release(release_root, "1.0.0")
    release = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    wheels = [bundle / item["filename"] for item in release["wheels"]]
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setattr(storage, "INSTALL_ROOT", store)
    layout = storage.Layout("fixture")
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    runtime = engine_module.Runtime(
        tmp_path / "python.exe", tmp_path / "uv.exe", "3.14.7", "0.12.10"
    )

    def candidate_run(command, *, cwd, env, timeout=120):
        if "venv" in command:
            executable = Path(command[-1]) / "Scripts" / "python.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fixture executable")
        if "--deployment-check" in command:
            return json.dumps(
                {"mcp_server_id": "wrong", "version": "1.0.0", "ready": True}
            )
        return ""

    monkeypatch.setattr(engine_module, "run", candidate_run)
    with pytest.raises(contracts.DeploymentError, match="readiness failed"):
        engine_module.preflight_release(layout, release, wheels, candidate, runtime)


@pytest.mark.usefixtures("deployment")
@pytest.mark.parametrize("source_package", ["fixture", "form-filling"], indirect=True)
def test_cli_packages_then_installs_through_existing_engine(source_package, tmp_path, monkeypatch, capsys):
    project, runtime_root, calls = source_package
    identity = tomllib.loads((project / "pyproject.toml").read_text())["project"]["name"]
    outside = tmp_path / "another checkout"
    outside.mkdir()
    monkeypatch.chdir(outside)
    assert cli.main(["package", "--source", str(project)]) == 0
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert not output.err and len(output.out.splitlines()) == 1
    assert result["mcp_server_name"] == identity and result["version"] == "1.0.0"
    assert len(calls) == 1 and calls[0][1]["cwd"] == project
    assert not (runtime_root / identity / "current.json").exists()
    assert cli.main(["install", "--source", str(project)]) == 0
    assert json.loads(capsys.readouterr().out)["installed_version"] == "1.0.0"
    assert len(calls) == 2
    assert not list((runtime_root / identity / "staging").iterdir())


@pytest.mark.usefixtures("deployment")
def test_package_wheel_prerequisite_is_registered_and_installed_without_package_source(source_package, tmp_path, capsys):
    """The MCP server build receives source while its package enters as a wheel."""
    project, runtime_root, calls = source_package
    (tmp_path / "package").mkdir()
    bundle = make_release(tmp_path / "package", "1.0.0", mcp_server="claims_runtime", metadata_name="claims-runtime")
    wheel = next(bundle.glob("*.whl"))
    lock = tmp_path / "package" / "pylock.toml"
    lock.write_text('lock-version="1.0"\npackages=[]\n')
    (project / "pyproject.toml").write_text(
        '[project]\nname="fixture"\nversion="1.0.0"\ndependencies=["claims-runtime==1.0.0"]\n'
    )
    options = ["--source", str(project), "--package-wheel", str(wheel), "--package-lock", str(lock)]
    assert cli.main(["package", *options]) == 0
    registered = json.loads(capsys.readouterr().out)
    assert len(calls) == 1 and calls[0][0][1] == "build"
    release_dir = runtime_root / "fixture" / "artifacts" / "1.0.0" / registered["manifest_sha256"]
    release = json.loads((release_dir / "manifest.json").read_text())
    assert release["schema"] == 2
    assert {entry["filename"] for entry in release["wheels"]} == {"fixture-1.0.0-py3-none-any.whl", wheel.name}
    assert (release_dir / wheel.name).read_bytes() == wheel.read_bytes()
    assert not (runtime_root / "fixture" / "current.json").exists()
    assert cli.main(["install", *options]) == 0
    assert json.loads(capsys.readouterr().out)["installed_version"] == "1.0.0"
    assert len(calls) == 2  # one server build per command; neither builds the package


@pytest.mark.usefixtures("deployment")
def test_uv_package_lock_is_exported_only_inside_disposable_staging(
    source_package, tmp_path, capsys
):
    project, runtime_root, calls = source_package
    package = tmp_path / "package"
    package.mkdir()
    bundle = make_release(
        package, "1.0.0", mcp_server="claims_runtime", metadata_name="claims-runtime"
    )
    wheel = next(bundle.glob("*.whl"))
    lock = package / "uv.lock"
    lock.write_text("version = 1\nrevision = 3\nrequires-python = \"==3.14.*\"\n")
    (package / "pyproject.toml").write_text(
        '[project]\nname="claims-runtime"\nversion="1.0.0"\n'
    )
    (project / "pyproject.toml").write_text(
        '[project]\nname="fixture"\nversion="1.0.0"\n'
        'dependencies=["claims-runtime==1.0.0"]\n'
    )

    options = [
        "--source", str(project), "--package-wheel", str(wheel),
        "--package-lock", str(lock),
    ]
    assert cli.main(["package", *options]) == 0
    registered = json.loads(capsys.readouterr().out)

    assert len(calls) == 2
    export_command, export_options = calls[0]
    assert export_command[1] == "export"
    assert export_options["cwd"] == package
    assert {"--locked", "--no-dev", "--no-emit-workspace", "--no-header"} <= set(export_command)
    assert export_command[export_command.index("--format") + 1] == "pylock.toml"
    exported = Path(export_command[export_command.index("--output-file") + 1])
    assert exported.name == "pylock.package.toml" and not exported.exists()
    assert calls[1][0][1] == "build"
    release_dir = (
        runtime_root / "fixture" / "artifacts" / "1.0.0"
        / registered["manifest_sha256"]
    )
    release = json.loads((release_dir / "manifest.json").read_text())
    assert wheel.name in {entry["filename"] for entry in release["wheels"]}
    assert not list((runtime_root / "fixture" / "staging").iterdir())


def test_uv_package_lock_requires_adjacent_project_before_build(
    source_package, tmp_path, capsys
):
    project, runtime_root, calls = source_package
    package = tmp_path / "package"
    package.mkdir()
    bundle = make_release(
        package, "1.0.0", mcp_server="claims_runtime", metadata_name="claims-runtime"
    )
    wheel = next(bundle.glob("*.whl"))
    lock = package / "uv.lock"
    lock.write_text("version = 1\n")
    (project / "pyproject.toml").write_text(
        '[project]\nname="fixture"\nversion="1.0.0"\n'
        'dependencies=["claims-runtime==1.0.0"]\n'
    )

    assert cli.main([
        "package", "--source", str(project), "--package-wheel", str(wheel),
        "--package-lock", str(lock),
    ]) == 2

    assert "adjacent regular pyproject.toml" in capsys.readouterr().err
    assert not calls and not (runtime_root / "fixture" / "registry.json").exists()


def use_native_source_lock(project):
    """Select the same canonical lock that Dependabot maintains for uv projects."""
    (project / "pylock.toml").unlink()
    lock = project / "uv.lock"
    lock.write_text('version = 1\nrevision = 3\nrequires-python = "==3.14.*"\n')
    return lock


def test_uv_source_lock_is_exported_without_changing_source_and_repeat_is_exact(source_package):
    project, runtime_root, calls = source_package
    lock = use_native_source_lock(project)
    before = lock.read_bytes()
    first = package_module.package(project)
    second = package_module.package(project)
    assert first == second
    assert lock.read_bytes() == before and not (project / "pylock.toml").exists()
    assert [command[1] for command, _ in calls] == ["export", "build", "export", "build"]
    for command, options in calls[::2]:
        assert options["cwd"] == project and "--locked" in command
        output = Path(command[command.index("--output-file") + 1])
        assert output.name == "pylock.source.toml" and not output.exists()
    assert not list((runtime_root / "fixture/staging").iterdir())


@pytest.mark.parametrize("effect", ["export", "build", "preflight", "stage", "copy", "publish", "registry"])
@pytest.mark.parametrize("timing", ["before", "after"])
def test_uv_source_packaging_repeats_after_interruption(source_package, monkeypatch, effect, timing):
    project, runtime_root, _ = source_package
    lock = use_native_source_lock(project)
    before = lock.read_bytes()
    run = package_module.run
    preflight = package_module.preflight_release
    atomic_json = storage.Layout.atomic_json
    fired = False

    def around(selected, operation, *args, staging_argument=None, **kwargs):
        nonlocal fired
        if selected and staging_argument is not None:
            path = Path(args[staging_argument])
            selected = path.name == ".publish" or path.parent.name == ".publish"
        interrupt = selected and not fired
        if interrupt and timing == "before":
            fired = True
            raise KeyboardInterrupt
        result = operation(*args, **kwargs)
        if interrupt and timing == "after":
            fired = True
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(package_module, "run", lambda command, **kwargs: around(
        command[1] == effect, run, command, **kwargs))
    monkeypatch.setattr(package_module, "preflight_release", lambda *args: around(
        effect == "preflight", preflight, *args))
    monkeypatch.setattr(storage.Layout, "atomic_json", lambda self, path, payload: around(
        effect == "registry" and path.name == "registry.json",
        atomic_json, self, path, payload))
    monkeypatch.setattr(package_module.os, "mkdir", partial(
        around, effect == "stage", package_module.os.mkdir, staging_argument=0))
    monkeypatch.setattr(package_module.shutil, "copyfile", partial(
        around, effect == "copy", package_module.shutil.copyfile, staging_argument=1))
    monkeypatch.setattr(package_module.os, "replace", partial(
        around, effect == "publish", package_module.os.replace, staging_argument=0))
    with pytest.raises(KeyboardInterrupt):
        package_module.package(project)
    assert fired and lock.read_bytes() == before
    registry = runtime_root / "fixture/registry.json"
    assert registry.exists() == (effect == "registry" and timing == "after")
    version_root = runtime_root / "fixture/artifacts/1.0.0"
    staged = version_root / ".publish"
    assert not staged.exists()
    published = list(version_root.iterdir()) if version_root.exists() else []
    if effect == "registry" or (effect == "publish" and timing == "after"):
        assert len(published) == 1 and (published[0] / "manifest.json").is_file()
    else:
        assert not published
    # An abrupt exit can leave the staging folder without running cleanup.
    staged.mkdir(parents=True)
    (staged / "manifest.json").write_bytes(b"interrupted copy")
    result = package_module.package(project)
    assert package_module.package(project) == result
    assert json.loads(registry.read_text())["versions"] == {"1.0.0": result["manifest_sha256"]}
    assert not (runtime_root / "fixture/current.json").exists()
    assert not staged.exists()
    assert not list((runtime_root / "fixture/staging").iterdir())


@pytest.mark.parametrize("input_name", ["uv.lock", "pyproject.toml"])
@pytest.mark.parametrize("phase", ["export", "build"])
def test_uv_source_input_change_stops_registry_commit(source_package, monkeypatch, input_name, phase):
    project, runtime_root, calls = source_package
    use_native_source_lock(project)
    original = package_module.run

    def change_input(command, **kwargs):
        result = original(command, **kwargs)
        if command[1] == phase:
            target = project / input_name
            target.write_text(target.read_text() + "\n# concurrent change\n")
        return result

    monkeypatch.setattr(package_module, "run", change_input)
    with pytest.raises(contracts.DeploymentError, match="changed during"):
        package_module.package(project)
    assert len(calls) == (1 if phase == "export" else 2)
    assert not (runtime_root / "fixture/registry.json").exists()
    assert not list((runtime_root / "fixture/staging").iterdir())


def test_uv_source_stale_lock_stops_before_build(source_package, monkeypatch):
    project, runtime_root, calls = source_package
    use_native_source_lock(project)
    original = package_module.run

    def reject_stale(command, **kwargs):
        if command[1] == "export":
            assert "--locked" in command
            raise contracts.DeploymentError("uv.lock needs to be updated")
        return original(command, **kwargs)

    monkeypatch.setattr(package_module, "run", reject_stale)
    with pytest.raises(contracts.DeploymentError, match="needs to be updated"):
        package_module.package(project)
    assert not calls and not (runtime_root / "fixture/registry.json").exists()


def test_uv_source_rejects_ambiguous_lockfiles_before_build(source_package):
    project, runtime_root, calls = source_package
    (project / "uv.lock").write_text("version = 1\n")
    with pytest.raises(contracts.DeploymentError, match="one canonical lockfile"):
        package_module.package(project)
    assert not calls and not list(runtime_root.glob("*/registry.json"))


@pytest.mark.parametrize("interruption", [None, "before", "after"])
def test_uv_source_lock_refresh_keeps_native_format_and_does_not_register(source_package, monkeypatch, interruption):
    project, runtime_root, calls = source_package
    lock = use_native_source_lock(project)
    if interruption:
        original = package_module.run
        fired = False

        def refresh(command, **kwargs):
            nonlocal fired
            if not fired and interruption == "before":
                fired = True
                raise KeyboardInterrupt
            result = original(command, **kwargs)
            if not fired and interruption == "after":
                fired = True
                raise KeyboardInterrupt
            return result

        monkeypatch.setattr(package_module, "run", refresh)
        with pytest.raises(KeyboardInterrupt):
            package_module.package(project, lock_only=True)
    for _ in range(2):
        assert package_module.package(project, lock_only=True) == {"lock": str(lock)}
    assert [command[1] for command, _ in calls] == ["lock"] * (3 if interruption == "after" else 2)
    assert all("--python" in command for command, _ in calls)
    assert not (project / "pylock.toml").exists()
    assert not (runtime_root / "fixture/registry.json").exists()


def test_uv_package_lock_change_during_export_stops_before_build(
    source_package, tmp_path, monkeypatch, capsys
):
    project, runtime_root, calls = source_package
    package = tmp_path / "package"
    package.mkdir()
    bundle = make_release(
        package, "1.0.0", mcp_server="claims_runtime", metadata_name="claims-runtime"
    )
    wheel = next(bundle.glob("*.whl"))
    lock = package / "uv.lock"
    lock.write_text("version = 1\n")
    (package / "pyproject.toml").write_text(
        '[project]\nname="claims-runtime"\nversion="1.0.0"\n'
    )
    (project / "pyproject.toml").write_text(
        '[project]\nname="fixture"\nversion="1.0.0"\n'
        'dependencies=["claims-runtime==1.0.0"]\n'
    )
    original_run = package_module.run

    def change_lock(command, **kwargs):
        result = original_run(command, **kwargs)
        if command[1] == "export":
            lock.write_text("version = 1\n# changed\n")
        return result

    monkeypatch.setattr(package_module, "run", change_lock)
    assert cli.main([
        "package", "--source", str(project), "--package-wheel", str(wheel),
        "--package-lock", str(lock),
    ]) == 2

    assert "changed during export" in capsys.readouterr().err
    assert len(calls) == 1 and calls[0][0][1] == "export"
    assert not (runtime_root / "fixture" / "registry.json").exists()
    assert not list((runtime_root / "fixture" / "staging").iterdir())


def test_package_lock_rejects_non_pep751_schema_before_build(
    source_package, tmp_path, capsys
):
    project, runtime_root, calls = source_package
    package = tmp_path / "package"
    package.mkdir()
    bundle = make_release(
        package, "1.0.0", mcp_server="claims_runtime", metadata_name="claims-runtime"
    )
    wheel = next(bundle.glob("*.whl"))
    lock = package / "renamed.lock"
    lock.write_text('version = 1\n[[package]]\nname = "dependency"\n')
    (project / "pyproject.toml").write_text(
        '[project]\nname="fixture"\nversion="1.0.0"\n'
        'dependencies=["claims-runtime==1.0.0"]\n'
    )

    assert cli.main([
        "package", "--source", str(project), "--package-wheel", str(wheel),
        "--package-lock", str(lock),
    ]) == 2

    assert "PEP 751" in capsys.readouterr().err
    assert not calls and not (runtime_root / "fixture" / "registry.json").exists()


@pytest.mark.parametrize("case", ["missing-lock", "wrong-version", "undeclared"])
def test_package_wheel_prerequisite_rejects_invalid_contract_before_build(source_package, tmp_path, capsys, case):
    project, runtime_root, calls = source_package
    (tmp_path / "package").mkdir()
    bundle = make_release(tmp_path / "package", "2.0.0" if case == "wrong-version" else "1.0.0",
                          mcp_server="claims_runtime", metadata_name="claims-runtime")
    wheel = next(bundle.glob("*.whl"))
    lock = tmp_path / "package" / "pylock.toml"
    lock.write_text('lock-version="1.0"\npackages=[]\n')
    if case != "undeclared":
        (project / "pyproject.toml").write_text(
            '[project]\nname="fixture"\nversion="1.0.0"\ndependencies=["claims-runtime==1.0.0"]\n'
        )
    options = ["package", "--source", str(project), "--package-wheel", str(wheel)]
    if case != "missing-lock":
        options.extend(["--package-lock", str(lock)])
    assert cli.main(options) == 2
    assert capsys.readouterr().err
    assert not calls and not (runtime_root / "fixture" / "registry.json").exists()


@pytest.mark.parametrize("python_version", ["3.14.0", "3.14.7", "3.15.3"])
def test_cli_lock_refresh_does_not_build_register_or_activate(source_package, capsys, monkeypatch, python_version):
    project, runtime_root, calls = source_package
    current = package_module.global_runtime(project)
    monkeypatch.setattr(
        package_module,
        "global_runtime",
        lambda source: engine_module.Runtime(current.python, current.uv, python_version, current.uv_version),
    )
    (project / "pylock.toml").unlink()
    assert cli.main(["package", "--source", str(project), "--lock"]) == 0
    assert json.loads(capsys.readouterr().out) == {"lock": str(project / "pylock.toml")}
    assert len(calls) == 1 and calls[0][0][1:3] == ["pip", "compile"]
    assert calls[0][0][calls[0][0].index("--python-version") + 1] == python_version
    assert not (runtime_root / "fixture/registry.json").exists()
    assert not (runtime_root / "fixture/current.json").exists()
    assert not list((runtime_root / "fixture/staging").iterdir())


@pytest.mark.usefixtures("deployment")
@pytest.mark.parametrize("selection", ["directory", "cwd", "git-root", "git-subdirectory", "named"])
def test_repository_install_derives_name_and_version(source_package, tmp_path, monkeypatch, capsys, selection):
    project, runtime_root, calls = source_package
    arguments = ["install"]
    if selection in {"git-root", "git-subdirectory", "named"}:
        repo = tmp_path / "repository"
        mcp_server = repo / "mcp-servers/selected-mcp-server"
        shutil.copytree(project, mcp_server)
        # Real Git discovery must ignore environments and include both tracked
        # and non-ignored new MCP server declarations without requiring a commit.
        (repo / ".gitignore").write_text('.venv/\n')
        shutil.copytree(project, repo / ".venv/ignored-mcp-server")
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        if selection != "named":
            subprocess.run(["git", "-C", str(repo), "add", "mcp-servers"], check=True, capture_output=True)
        if selection == "named":
            other = repo / "mcp-servers/other"
            shutil.copytree(project, other)
            (other / "pyproject.toml").write_text('[project]\nname="other"\nversion="9.8.7"\n')
            arguments += ["--mcp-server-name", "fixture"]
        monkeypatch.chdir(repo / "mcp-servers" if selection == "git-subdirectory" else repo)
        # Git environment overrides must not select a different checkout.
        monkeypatch.setenv("GIT_DIR", str(tmp_path / "absent.git"))
        project = mcp_server
    elif selection == "cwd":
        monkeypatch.chdir(project)
    else:
        arguments += ["--source", str(project), "--mcp-server-name", "fixture"]
    assert cli.main(arguments) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["mcp_server_name"] == "fixture" and result["installed_version"] == "1.0.0"
    assert len(calls) == 1 and calls[0][1]["cwd"] == project
    selection_record = json.loads((runtime_root / "fixture/current.json").read_text())
    assert selection_record["schema"] == 1 and selection_record["mcp_server_id"] == "fixture"
    assert not list((runtime_root / "fixture/staging").iterdir())


@pytest.mark.parametrize("case", ["ambiguous", "duplicate", "unknown", "unsafe-name", "not-git", "failed-git", "empty"])
def test_repository_selection_refuses_before_build_or_install(source_package, tmp_path, monkeypatch, capsys, case):
    project, runtime_root, calls = source_package
    repo = tmp_path / "repository"
    repo.mkdir()
    if case != "empty":
        shutil.copytree(project, repo / "mcp-servers/one")
    if case in {"ambiguous", "duplicate"}:
        other = repo / "mcp-servers/two"
        shutil.copytree(project, other)
        if case == "ambiguous":
            (other / "pyproject.toml").write_text('[project]\nname="other"\nversion="1.0.0"\n')
    if case != "not-git":
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    if case == "failed-git":
        def fail(*args, **kwargs):
            raise contracts.DeploymentError("Git query failed")
        monkeypatch.setattr(package_module, "run", fail)
    arguments = ["install", "--source", str(repo)]
    if case in {"unknown", "unsafe-name"}:
        arguments += ["--mcp-server-name", "absent" if case == "unknown" else "../escape"]
    assert cli.main(arguments) == 2
    output = capsys.readouterr()
    assert not output.out and output.err
    assert not calls and not list(runtime_root.iterdir())


@pytest.mark.parametrize("case", ["no-project", "dynamic-version", "invalid-name", "invalid-version", "wrong-schema", "extra-field", "invalid-module", "missing-lock", "wheel-version", "changed-metadata"])
def test_source_contract_and_build_failures_do_not_activate(source_package, monkeypatch, capsys, case):
    project, runtime_root, calls = source_package
    declarations = {
        "no-project": '[tool.fixture]\nvalue=1\n',
        "dynamic-version": '[project]\nname="fixture"\ndynamic=["version"]\n',
        "invalid-name": '[project]\nname="../escape"\nversion="1.0.0"\n',
        "invalid-version": '[project]\nname="fixture"\nversion="latest"\n',
        "wheel-version": '[project]\nname="fixture"\nversion="2.0.0"\n',
    }
    if case in declarations:
        (project / "pyproject.toml").write_text(declarations[case])
    configs = {"wrong-schema": {"schema": True, "module": "fixture"},
               "extra-field": {"schema": 2, "module": "fixture", "command": "whoami"},
               "invalid-module": {"schema": 2, "module": "../escape"}}
    if case in configs:
        (project / "mcp-server.json").write_text(json.dumps(configs[case]))
    if case == "missing-lock":
        (project / "pylock.toml").unlink()
    if case == "changed-metadata":
        build = package_module.run
        def changing_build(*args, **kwargs):
            result = build(*args, **kwargs)
            (project / "pyproject.toml").write_text('[project]\nname="fixture"\nversion="2.0.0"\n')
            return result
        monkeypatch.setattr(package_module, "run", changing_build)
    assert cli.main(["install", "--source", str(project)]) == 2
    assert capsys.readouterr().err
    assert len(calls) == (1 if case in {"wheel-version", "changed-metadata"} else 0)
    assert not list(runtime_root.glob("*/current.json"))
    assert not list(runtime_root.glob("*/registry.json"))
    assert not list(runtime_root.glob("*/staging/*"))


@pytest.mark.parametrize("filename", ["mcp-server.json", "pyproject.toml", "pylock.toml"])
def test_source_files_cannot_escape_selected_directory(source_package, tmp_path, capsys, filename):
    project, runtime_root, calls = source_package
    target = tmp_path / filename
    target.write_bytes((project / filename).read_bytes())
    (project / filename).unlink()
    try:
        (project / filename).symlink_to(target)
    except OSError:
        pytest.skip("OS denied symlink creation")
    assert cli.main(["install", "--source", str(project)]) == 2
    assert "escapes" in capsys.readouterr().err
    assert not calls and not list(runtime_root.glob("*/current.json"))


@pytest.mark.parametrize("failure", ["build", "metadata-selection", "check"])
def test_repository_install_preserves_previous_selection_on_failure(deployment, source_package, monkeypatch, capsys, failure):
    engine, _, failures = deployment
    project, runtime_root, _ = source_package
    make_release(runtime_root, "0.9.0")
    engine.install("fixture", "0.9.0")
    current = runtime_root / "fixture/current.json"
    before = current.read_bytes()
    if failure == "build":
        def fail(*args, **kwargs):
            raise contracts.DeploymentError("build failed")
        monkeypatch.setattr(package_module, "run", fail)
    elif failure == "metadata-selection":
        monkeypatch.setattr(package_module, "package", lambda source, **_options: {"mcp_server_name": "other", "version": "1.0.0"})
    else:
        failures["phase"] = "check"
    assert cli.main(["install", "--source", str(project)]) == 2
    assert capsys.readouterr().err
    assert current.read_bytes() == before
    assert not list(runtime_root.glob("*/staging/*"))
    assert not list(runtime_root.glob("*/versions/1.0.0/*"))


@pytest.mark.parametrize("source_package", ["ceratops_mcp_server_manager"], indirect=True)
def test_manager_source_installer_upgrades_existing_selection(deployment, source_package, monkeypatch, capsys):
    engine, _, _ = deployment
    project, runtime_root, calls = source_package
    make_release(
        runtime_root, "0.9.0", mcp_server="ceratops_mcp_server_manager"
    )
    engine.install("ceratops_mcp_server_manager", "0.9.0")
    previous = engine.selected("ceratops_mcp_server_manager")
    module = load("deploy-mcp-server-manager")
    monkeypatch.setattr(module, "SOURCE", project)
    monkeypatch.setattr(module, "run", lambda *args, **kwargs: "")
    monkeypatch.setattr(module, "ensure_launchers", lambda layout: None)
    assert module.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["mcp_server_name"] == "ceratops_mcp_server_manager" and result["installed_version"] == "1.0.0"
    assert len(calls) == 1
    assert (runtime_root / "ceratops_mcp_server_manager/versions/0.9.0" / previous["instance"]).is_dir()
    assert not list(runtime_root.glob("*/staging/*"))


@pytest.mark.parametrize("source_package", ["ceratops_mcp_server_manager"], indirect=True)
@pytest.mark.parametrize("interrupted_server", ["fixture", "independent"])
@pytest.mark.parametrize("interrupt", ["before", "after"])
def test_manager_install_discovers_launchers_and_resumes_after_each_server_effect(
    deployment, source_package, monkeypatch, capsys, interrupted_server, interrupt
):
    engine, _, _ = deployment
    project, runtime_root, _ = source_package
    for name in ("fixture", "independent"):
        make_release(runtime_root, "1.0.0", mcp_server=name)
        engine.install(name, "1.0.0")
    fixture_selection = (runtime_root / "fixture/current.json").read_bytes()
    independent_selection = (runtime_root / "independent/current.json").read_bytes()
    fixture_launcher = runtime_root / "fixture/bin/fixture.py"
    independent_launcher = runtime_root / "independent/bin/independent.py"
    fixture_launcher.write_bytes(b"old template")
    independent_launcher.write_bytes(b"old template")
    (runtime_root / "unselected").mkdir()
    unrelated = runtime_root / "notes.txt"
    unrelated.write_text("leave alone")
    module = load("deploy-mcp-server-manager")
    monkeypatch.setattr(module, "SOURCE", project)
    monkeypatch.setattr(module, "run", lambda *args, **kwargs: "")
    monkeypatch.setattr(module, "ensure_launchers", lambda layout: None)
    original_refresh = engine_module.Engine.refresh_launcher
    failed = False

    def interrupt_target(selected_engine, name):
        nonlocal failed
        if name == interrupted_server and not failed:
            failed = True
            if interrupt == "before":
                raise contracts.DeploymentError("target interrupted")
            original_refresh(selected_engine, name)
            raise contracts.DeploymentError("target interrupted")
        return original_refresh(selected_engine, name)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(engine_module.Engine, "refresh_launcher", interrupt_target)
        assert module.main() == 2
    completed = "fixture" if interrupted_server == "independent" else "none"
    assert f"manager installed; launchers refreshed: {completed}" in capsys.readouterr().err
    manager_selection = engine.selected("ceratops_mcp_server_manager")
    assert (fixture_launcher.read_bytes() != b"old template") is (
        interrupted_server == "independent" or interrupt == "after"
    )
    assert (independent_launcher.read_bytes() != b"old template") is (
        interrupted_server == "independent" and interrupt == "after"
    )

    assert module.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert [item["mcp_server_name"] for item in result["refreshed_launchers"]] == ["fixture", "independent"]
    expected_updates = (
        [interrupt == "before", True]
        if interrupted_server == "fixture"
        else [False, interrupt == "before"]
    )
    assert [item["launcher_updated"] for item in result["refreshed_launchers"]] == expected_updates
    assert engine.selected("ceratops_mcp_server_manager") == manager_selection
    assert (runtime_root / "fixture/current.json").read_bytes() == fixture_selection
    assert (runtime_root / "independent/current.json").read_bytes() == independent_selection
    assert independent_launcher.read_bytes() == fixture_launcher.read_bytes()
    assert unrelated.read_text() == "leave alone"
    assert not (runtime_root / "unselected/bin").exists()


def test_manager_install_scans_only_real_selected_server_directories(
    deployment, tmp_path, monkeypatch, capsys
):
    engine, _, _ = deployment
    module = load("deploy-mcp-server-manager")
    make_release(tmp_path, "1.0.0")
    engine.install("fixture", "1.0.0")
    (tmp_path / "unselected").mkdir()
    (tmp_path / "notes.txt").write_text("unrelated")
    (tmp_path / "INVALID").mkdir()
    assert module.installed_server_names(engine) == ["fixture"]

    linked = tmp_path / "linked"
    try:
        linked.symlink_to(tmp_path / "fixture", target_is_directory=True)
    except OSError:
        pass  # Windows may deny symlink creation outside developer mode.
    else:
        assert module.installed_server_names(engine) == ["fixture"]

    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "current.json").write_text("{}")
    with pytest.raises(contracts.DeploymentError):
        module.installed_server_names(engine)
    monkeypatch.setattr(module, "global_runtime", lambda source: object())
    monkeypatch.setattr(module, "manager_build_environment", lambda *_args: pytest.fail("packaging must not start"))
    assert module.main() == 2
    assert capsys.readouterr().err
    assert not (tmp_path / "ceratops_mcp_server_manager").exists()


@pytest.mark.parametrize("arguments", [
    ["package"], ["package", "--source", ".", "--root", "elsewhere"],
    ["install", "fixture", "1.0.0"], ["install", "--version", "1.0.0"],
    ["install", "--mcp-server-id", "fixture"], ["install", "--lock"],
    ["install", "--root", "elsewhere"],
])
def test_cli_package_requires_explicit_source_and_rejects_extra_inputs(arguments, capsys):
    with pytest.raises(SystemExit) as error:
        cli.main(arguments)
    assert error.value.code == 2
    assert "error:" in capsys.readouterr().err


def test_cli_package_failure_keeps_complete_diagnostics(monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise contracts.DeploymentError("x" * 5000 + " useful diagnostic")

    monkeypatch.setattr(package_module, "package", fail)
    assert cli.main(["package", "--source", "."]) == 2
    output = capsys.readouterr()
    diagnostic = json.loads(output.err)["error"]
    assert output.out == "" and diagnostic == "x" * 5000 + " useful diagnostic"
    assert diagnostic.endswith("useful diagnostic")


@pytest.mark.parametrize("failure", [None, "libraries", "package"])
def test_source_install_uses_manager_packaging_and_cleans_temporary_libraries(tmp_path, monkeypatch, failure):
    module = load("deploy-mcp-server-manager")
    monkeypatch.setattr(storage, "INSTALL_ROOT", tmp_path / "installed")
    engine = engine_module.Engine()
    runtime = engine_module.Runtime(tmp_path / "python.exe", tmp_path / "uv.exe", "3.14.7", "0.12.10")
    calls = []
    original_path = sys.path.copy()

    def provision(command, **kwargs):
        if command[1] == "export":
            assert command[command.index("--project") + 1] == str(module.SOURCE.parents[1] / "scripts")
            assert command[command.index("--package") + 1] == "ceratops_mcp_server_manager"
            assert {"--locked", "--no-dev", "--no-default-groups", "--no-emit-workspace"} <= set(command)
            Path(command[command.index("--output-file") + 1]).write_text('lock-version="1.0"\npackages=[]\n')
            return ""
        libraries = Path(command[command.index("--target") + 1])
        calls.append(libraries)
        assert command[:4] == [str(runtime.uv), "pip", "sync", str(libraries.parent / "pylock.toml")]
        assert "--require-hashes" in command and "--only-binary" in command
        libraries.mkdir()
        if failure == "libraries":
            raise contracts.DeploymentError("library provisioning failed")
        return ""

    def package(source):
        assert source == module.SOURCE
        assert sys.path[0] == str(calls[0])
        if failure == "package":
            raise contracts.DeploymentError("package failed")
        return {"mcp_server_name": "ceratops_mcp_server_manager", "version": "0.2.3"}

    monkeypatch.setattr(module, "run", provision)
    monkeypatch.setattr(package_module, "package", package)
    if failure:
        with pytest.raises(contracts.DeploymentError, match="failed"):
            with module.manager_build_environment(engine, runtime) as build:
                build(module.SOURCE)
    else:
        with module.manager_build_environment(engine, runtime) as build:
            assert build(module.SOURCE)["version"] == "0.2.3"
    assert sys.path == original_path
    assert len(calls) == 1 and not calls[0].parent.exists()
    assert not list(engine.layout.path("staging").iterdir())


@pytest.mark.parametrize("state", ["first-install", "already-installed", "packaging-failed", "wrong-name", "launcher-failed", "install-failed"])
def test_source_install_stops_before_later_mutation_on_failure(monkeypatch, capsys, state):
    module = load("deploy-mcp-server-manager")
    events = []
    runtime = object()

    def install(identity, version):
        events.append("install")
        assert identity == "ceratops_mcp_server_manager" and version == "0.2.3"
        if state == "install-failed":
            raise contracts.DeploymentError("install failed")
        return {"mcp_server_name": identity, "installed_version": version}

    engine = SimpleNamespace(
        selected=lambda identity: {} if state == "already-installed" else None,
        layout=object(),
        install=install,
    )

    @contextmanager
    def manager_build_environment(selected_engine, selected_runtime):
        assert selected_engine is engine and selected_runtime is runtime
        events.append("package")
        if state == "packaging-failed":
            raise contracts.DeploymentError("package failed")
        result = {"mcp_server_name": "other" if state == "wrong-name" else "ceratops_mcp_server_manager", "version": "0.2.3"}
        yield {module.SOURCE: result}.__getitem__

    def ensure_launchers(layout):
        events.append("launchers")
        if state == "launcher-failed":
            raise contracts.DeploymentError("launcher failed")

    monkeypatch.setattr(module, "global_runtime", {module.SOURCE: runtime}.__getitem__)
    monkeypatch.setattr(module, "Engine", lambda: engine)
    monkeypatch.setattr(module, "manager_build_environment", manager_build_environment)
    monkeypatch.setattr(module, "ensure_launchers", ensure_launchers)
    success = state in {"first-install", "already-installed"}
    monkeypatch.setattr(module, "installed_server_names", lambda _engine: [])
    assert module.main() == (0 if success else 2)
    output = capsys.readouterr()
    if success:
        assert events == ["package", "launchers", "install"]
        assert json.loads(output.out)["installed_version"] == "0.2.3" and not output.err
    else:
        expected = ["package"]
        if state in {"launcher-failed", "install-failed"}:
            expected.append("launchers")
        if state == "install-failed":
            expected.append("install")
        assert events == expected
        assert not output.out and output.err


def test_first_install_import_needs_no_third_party_site_packages(tmp_path):
    script = ROOT / "scripts/deploy-mcp-server-manager.py"
    code = "import runpy,sys; sys.path.insert(0,sys.argv[1]); module=runpy.run_path(sys.argv[2]); assert callable(module['manager_build_environment'])"
    result = subprocess.run([sys.executable, "-S", "-B", "-c", code, str(script.parent), str(script)],
                            cwd=tmp_path, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("operation", ["package", "install"])
def test_source_cli_needs_only_mcp_server_package_not_repository_scripts(tmp_path, operation):
    """Exercise the command with only the MCP server package importable."""
    isolated = tmp_path / "standalone"
    isolated.mkdir()
    package_root = ROOT / "mcp-servers/ceratops_mcp_server_manager"
    shutil.copytree(package_root, isolated / "ceratops_mcp_server_manager", ignore=shutil.ignore_patterns("__pycache__"))
    seed = tmp_path / "seed"
    seed.mkdir()
    bundle = make_release(seed, "1.0.0")
    project = tmp_path / "reviewed source"
    project.mkdir()
    (project / "mcp-server.json").write_text(json.dumps({"schema": 2, "module": "fixture"}))
    (project / "pyproject.toml").write_text('[project]\nname="fixture"\nversion="1.0.0"\n')
    (project / "pylock.toml").write_text('lock-version="1.0"\npackages=[]\n')
    code = """
import shutil, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from ceratops_mcp_server_manager import packaging, storage
from ceratops_mcp_server_manager.cli import main
from ceratops_mcp_server_manager.engine import Engine, Runtime
storage.INSTALL_ROOT = Path(sys.argv[2])
packaging.global_runtime = lambda source: Runtime(Path(sys.executable), Path('uv.exe'), '3.14.7', '0.12.10')
def build(command, **kwargs):
    shutil.copyfile(sys.argv[4], Path(command[command.index('--out-dir') + 1]) / Path(sys.argv[4]).name)
    return ''
packaging.run = build
packaging.preflight_release = lambda *_args: None
def install(self, mcp_server_name, version):
    assert mcp_server_name == 'fixture' and version == '1.0.0'
    assert (storage.INSTALL_ROOT / mcp_server_name / 'registry.json').is_file()
    return {'mcp_server_name': mcp_server_name, 'installed_version': version}
Engine.install = install
raise SystemExit(main([sys.argv[5], '--source', sys.argv[3]]))
"""
    store = tmp_path / "installed"
    result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(isolated), str(store), str(project), str(next(bundle.glob("*.whl"))), operation],
                            cwd=isolated, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["mcp_server_name"] == "fixture"
    assert (store / "fixture/registry.json").is_file()
    assert not (store / "fixture/current.json").exists()


def test_package_cache_is_removed_with_operation_scratch(source_package):
    project, runtime_root, calls = source_package
    layout = storage.Layout("fixture")
    staged = layout.directory("artifacts", "1.0.0", ".publish")
    (staged / "manifest.json").write_bytes(b"interrupted first publication")
    with layout.lock("deployment"):
        maintenance = layout.maintain()
    assert str(staged) in maintenance["removed"]
    assert not maintenance["errors"] and not staged.parent.exists()
    assert not layout.path("registry.json").exists()
    package_module.package(project)
    caches = {Path(kwargs["env"]["UV_CACHE_DIR"]) for _, kwargs in calls}
    assert caches and all(path.name == "uv-cache" for path in caches)
    assert all(path.is_relative_to(runtime_root / "fixture/staging") for path in caches)
    assert all(not path.exists() for path in caches)
    assert not (runtime_root / "fixture/cache").exists()


def test_native_package_uses_declared_workspace_lock(source_package):
    project, runtime_root, calls = source_package
    (project / "pylock.toml").unlink()
    common = project.parent / "scripts"
    common.mkdir()
    (common / "pyproject.toml").write_text('[project]\nname="workspace"\nversion="0.0.0"\n')
    (common / "uv.lock").write_text('version=1\n')
    metadata = project / "pyproject.toml"
    metadata.write_text(metadata.read_text() + '\n[tool.ceratops]\ndependency-project="../scripts"\n')
    before = metadata.read_bytes()
    first = package_module.package(project)
    assert package_module.package(project) == first
    exports = [command for command, _options in calls if command[1] == "export"]
    assert len(exports) == 2
    assert all(command[command.index("--project") + 1] == str(common) for command in exports)
    assert all(command[command.index("--package") + 1] == "fixture" for command in exports)
    assert all("--no-emit-workspace" in command and "--no-dev" in command for command in exports)
    assert metadata.read_bytes() == before and not (project / "uv.lock").exists()
    assert not list((runtime_root / "fixture/staging").iterdir())
