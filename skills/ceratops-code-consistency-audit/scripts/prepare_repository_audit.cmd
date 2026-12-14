@echo off
rem PATH-only bootstrap; Python owns repository inspection and filesystem safety.
setlocal
set "ERRORLEVEL="

for %%I in (py.exe) do if not "%%~$PATH:I"=="" (
    call "%%~$PATH:I" -3 -c "import sys;raise SystemExit(0 if sys.version_info >= (3,11) else 1)" >nul 2>nul
    if not errorlevel 1 (
        set "CERATOPS_PREFLIGHT_PYTHON_EXECUTABLE=%%~$PATH:I"
        set "CERATOPS_PREFLIGHT_PYTHON_ARGUMENT=-3"
        goto run_preflight
    )
)

for %%I in (python3.exe python3.cmd python3.bat) do if not "%%~$PATH:I"=="" (
    call "%%~$PATH:I" -c "import sys;raise SystemExit(0 if sys.version_info >= (3,11) else 1)" >nul 2>nul
    if not errorlevel 1 (
        set "CERATOPS_PREFLIGHT_PYTHON_EXECUTABLE=%%~$PATH:I"
        set "CERATOPS_PREFLIGHT_PYTHON_ARGUMENT="
        goto run_preflight
    )
)

for %%I in (python.exe python.cmd python.bat) do if not "%%~$PATH:I"=="" (
    call "%%~$PATH:I" -c "import sys;raise SystemExit(0 if sys.version_info >= (3,11) else 1)" >nul 2>nul
    if not errorlevel 1 (
        set "CERATOPS_PREFLIGHT_PYTHON_EXECUTABLE=%%~$PATH:I"
        set "CERATOPS_PREFLIGHT_PYTHON_ARGUMENT="
        goto run_preflight
    )
)

echo {"error":{"code":"python_not_discoverable","message":"Python 3.11+ is not discoverable on PATH; use the Codex bundled workspace dependency loader"},"missing_runtimes":["python"],"workspace_dependency_loader_required":true}
exit /b 2

:run_preflight
rem Read the helper's exit code on its own line, after the discovery block.
call "%CERATOPS_PREFLIGHT_PYTHON_EXECUTABLE%" %CERATOPS_PREFLIGHT_PYTHON_ARGUMENT% "%~dp0prepare_repository_audit.py" %*
exit /b %errorlevel%
