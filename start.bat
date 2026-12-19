@echo off
chcp 65001 >nul
cd /d "%~dp0"

where py >nul 2>&1
if %errorlevel%==0 (
    echo Using: py -3
    py -3 worker.py
    goto :end
)

for /f "delims=" %%I in ('where python 2^>nul') do (
    echo %%I | findstr /I "WindowsApps" >nul
    if errorlevel 1 (
        echo Using: %%I
        "%%I" worker.py
        goto :end
    )
)

where uv >nul 2>&1
if %errorlevel%==0 (
    echo Using: uv run python
    uv run python worker.py
    goto :end
)

echo [ERROR] No real Python interpreter found in PATH (only WindowsApps Store alias or missing).
echo Run `Get-Command python, py, python3, uv, conda -All` in PowerShell to locate your Python.

:end
echo.
echo [gw-repl exited with code %errorlevel%]
pause
