"""Provide disposable pytest environments without changing caller configuration.

Each checkout owns a disposable pytest directory. Nested commands use separate
subdirectories. The top-level caller waits for its workers before starting again.
This module is internal test infrastructure, with no independent entrypoint.
"""

from __future__ import annotations

import errno
import hashlib
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager


def _scratch_entry(path: pathlib.Path) -> os.stat_result | None:
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(entry.st_mode) or getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError(f"Unsafe test scratch directory: {path}")
    return entry


if sys.platform == "win32":
    def _unlink_readonly_scratch_hardlink(path: str) -> None:
        """Remove the owned name while retaining attributes shared by other links."""
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        open_file = kernel.CreateFileW
        open_file.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        open_file.restype = wintypes.HANDLE
        set_info = kernel.SetFileInformationByHandle
        set_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        set_info.restype = wintypes.BOOL
        close_handle = kernel.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        native_path = os.path.abspath(path)
        if not native_path.startswith("\\\\?\\"):
            if native_path.startswith("\\\\"):
                native_path = "\\\\?\\UNC\\" + native_path[2:]
            else:
                native_path = "\\\\?\\" + native_path
        # DELETE access, share read/write/delete, OPEN_EXISTING, OPEN_REPARSE_POINT.
        handle = open_file(native_path, 0x00010000, 7, None, 3, 0x00200000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise OSError(f"Cannot open test scratch link {path}: {ctypes.WinError(ctypes.get_last_error())}")
        try:
            # FileDispositionInfoEx: unlink this name and ignore read-only.
            disposition = wintypes.DWORD(0x01 | 0x02 | 0x10)
            if not set_info(handle, 21, ctypes.byref(disposition), ctypes.sizeof(disposition)):
                raise OSError(f"Cannot unlink test scratch link {path}: {ctypes.WinError(ctypes.get_last_error())}")
        finally:
            close_handle(handle)


def _remove_readonly_scratch(
    remove: Callable[[str], object], path: str, error: BaseException,
) -> None:
    entry = pathlib.Path(path).lstat()
    if sys.platform == "win32":
        if (not isinstance(error, PermissionError)
                or entry.st_mode & stat.S_IWRITE
                or getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise error
        if stat.S_ISREG(entry.st_mode) and entry.st_nlink > 1:
            _unlink_readonly_scratch_hardlink(path)
            return
        os.chmod(path, entry.st_mode | stat.S_IWRITE)
        remove(path)
        return
    raise error


def _remove_test_scratch(directory: pathlib.Path) -> None:
    """Remove this runner's private directory without following a redirected path."""
    if any(path.is_symlink() or path.is_junction() for path in directory.parents):
        raise OSError(f"Test scratch has a linked parent: {directory}")
    entry = _scratch_entry(directory)
    if entry is None:
        return
    if sys.platform != "win32" and (entry.st_uid != os.getuid() or entry.st_mode & 0o077):
        raise OSError(f"Test scratch must be private to the current user: {directory}")
    try:
        shutil.rmtree(directory, onexc=_remove_readonly_scratch)
    except OSError as exc:
        raise OSError(f"Cannot remove test scratch {directory}: {exc}") from exc


@contextmanager
def _owned_test_scratch(
    checkout: pathlib.Path, parent: pathlib.Path | None, environ: Mapping[str, str],
) -> Iterator[pathlib.Path]:
    """One top-level test tree owns this checkout's scratch until its workers exit."""
    checkout = checkout.resolve()
    linked = checkout.parent.parent.name.casefold() == "worktrees"
    project = checkout.parent.name if linked else checkout.name
    projects = checkout.parents[2] if linked else checkout.parent
    configured_temp = pathlib.Path(environ.get("CERATOPS_TASK_TEMP_ROOT") or projects / "tmp")
    parent = pathlib.Path(os.path.abspath(checkout / (parent or environ.get("PYTEST_DEBUG_TEMPROOT") or configured_temp)))
    project_temp = configured_temp / project
    # SDLC can pass an already-qualified task directory. Always take the
    # checkout identity from the working tree, including on the release branch.
    base = configured_temp if parent == project_temp or parent.parent == project_temp else parent
    key = checkout.name
    configured_projects = environ.get("CERATOPS_PROJECTS_ROOT")
    if ((configured_projects and projects != pathlib.Path(configured_projects).resolve())
            or (not configured_projects and (base != configured_temp or configured_temp.parent != projects))
            or (linked and key.casefold() == project.casefold())):
        # A caller can share a temp base across unrelated same-named clones.
        key = hashlib.sha256(os.fsencode(os.path.normcase(str(checkout)))).hexdigest()[:16]
    scope = base / project / key / ".pytest-scratch"
    inherited = environ.get("CERATOPS_PYTEST_SCRATCH_ROOT")
    active = pathlib.Path(inherited) if inherited else None
    owner = next((p for p in (active, *active.parents) if p.name == ".pytest-scratch"), None) if active else None
    nested = active is not None and owner is not None and (
        parent == active or scope == owner or parent == owner.parent.parent.parent
    )
    target = active if nested and active is not None else scope
    for path in (parent, *parent.parents, target, *target.parents):
        if path.is_symlink() or path.is_junction():
            raise OSError(f"Test scratch cannot pass through a linked directory: {path}")
    if nested:
        directory = pathlib.Path(tempfile.mkdtemp(prefix="_nested-", dir=target))
    else:
        directory = scope
        _remove_test_scratch(directory)
        directory.mkdir(parents=True, mode=0o700)
    try:
        yield directory
    finally:
        # Test commands join their workers before returning. After a hard stop,
        # the next top-level invocation runs only once that worker tree has exited.
        _remove_test_scratch(directory)
        if not nested:
            # rmdir leaves the checkout's other files in place, even if one just arrived.
            try:
                scope.parent.rmdir()
            except OSError as exc:
                if exc.errno not in {errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST}:
                    raise


class PytestEnvironmentError(RuntimeError):
    """Report an unmet test-environment precondition before starting pytest."""


def _git(
    cwd: pathlib.Path,
    environ: Mapping[str, str],
    *arguments: str,
    allowed: tuple[int, ...] = (0,),
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *arguments], cwd=cwd, env=environ, capture_output=True,
        text=True, encoding="utf-8", errors="replace", check=False,
    )
    if result.returncode not in allowed:
        raise PytestEnvironmentError(
            f"Git template setup failed: {result.stderr.strip() or result.returncode}"
        )
    return result


def _template_directory(
    cwd: pathlib.Path, environ: Mapping[str, str]
) -> pathlib.Path | None:
    """Resolve Git's environment/config/default template precedence read-only."""
    selected = environ.get("GIT_TEMPLATE_DIR")
    if selected is None:
        configured = _git(
            cwd, environ, "config", "--path", "--get", "init.templateDir",
            allowed=(0, 1),
        )
        if configured.returncode == 0:
            selected = configured.stdout.rstrip("\r\n")
    if selected is None:
        default = _git(cwd, environ, "var", "GIT_TEMPLATE_DIR", allowed=(0, 129))
        if default.returncode == 0:
            selected = default.stdout.rstrip("\r\n")
        else:
            # Older Git for Windows exposes its installation prefix via exec-path.
            executable = _git(cwd, environ, "--exec-path").stdout.strip()
            selected = str(
                pathlib.Path(executable).parent.parent / "share" / "git-core" / "templates"
            )
    if not selected:
        return None  # An explicitly empty template disables Git's default files.
    source = (cwd / selected).resolve()
    if not source.is_dir():
        raise PytestEnvironmentError(f"Git template directory is unavailable: {source}")
    return source


def _windows_git_environment(
    root: pathlib.Path, cwd: pathlib.Path, environ: dict[str, str]
) -> None:
    """Enable long paths in child Git commands and newly initialized repositories.

    Local receive-pack clears command-scoped Git configuration. The private
    template also writes the setting into disposable repositories so local pushes
    keep it. Copy the selected template, including hooks and info, before editing
    its config; never modify installed templates or follow a config link on write.
    This does not remove Git's separate startup limit on repository root paths.
    """
    try:
        count = int(environ.get("GIT_CONFIG_COUNT") or "0")
    except ValueError as exc:
        raise PytestEnvironmentError("GIT_CONFIG_COUNT must be a nonnegative integer") from exc
    if count < 0:
        raise PytestEnvironmentError("GIT_CONFIG_COUNT must be a nonnegative integer")
    environ[f"GIT_CONFIG_KEY_{count}"] = "core.longpaths"
    environ[f"GIT_CONFIG_VALUE_{count}"] = "true"
    environ["GIT_CONFIG_COUNT"] = str(count + 1)
    source = _template_directory(cwd, environ)
    template = root / "git-template"
    if source is None:
        template.mkdir()
    else:
        shutil.copytree(source, template, symlinks=True)
    config = template / "config"
    if config.is_symlink() or config.is_junction():
        raise PytestEnvironmentError("Git template config must not be a link")
    if config.exists():
        config.chmod(config.stat().st_mode | stat.S_IWUSR)
    _git(cwd, environ, "config", "--file", str(config), "--replace-all", "core.longpaths", "true")
    environ["GIT_TEMPLATE_DIR"] = str(template)


@contextmanager
def isolated_environment(
    cwd: pathlib.Path,
    *,
    environ: Mapping[str, str] | None = None,
    windows: bool | None = None,
    temporary_root: pathlib.Path | None = None,
) -> Iterator[dict[str, str]]:
    """Yield child-only defaults and clean up on success, failure or interruption.

    A supplied temp base still isolates each checkout. Child processes receive
    private pytest, Python and Git settings; the caller's environment is untouched.
    """
    child = dict(os.environ if environ is None else environ)
    with _owned_test_scratch(cwd, temporary_root, child) as root:
        for variable in ("CERATOPS_PROJECTS_ROOT", "CERATOPS_TASK_TEMP_ROOT"):
            child.pop(variable, None)
        child["CERATOPS_PYTEST_SCRATCH_ROOT"] = str(root)
        child["PYTHONPYCACHEPREFIX"] = str(root / "python-cache")
        for variable in ("TMP", "TEMP", "TMPDIR", "PYTEST_DEBUG_TEMPROOT"):
            child[variable] = str(root)
        if windows is None:
            windows = os.name == "nt"
        if windows:
            _windows_git_environment(root, cwd, child)
        yield child
