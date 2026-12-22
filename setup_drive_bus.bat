@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"

echo ============================================================
echo   gw-repl One-Click 1P Google Drive Bus OAuth Setup
echo ============================================================
echo Drag and drop your Google Cloud Desktop OAuth JSON file onto
echo this script, or pass --client-secret-file path\to\oauth.json.
echo.

set "EXTRA_ARGS=%*"
if not "%~1"=="" (
    if exist "%~1" (
        set "EXTRA_ARGS=--client-secret-file "%~1""
    )
)

where py >nul 2>&1
if %errorlevel%==0 (
    py -3 -m gw_repl.cli setup-drive-bus --root "%~dp0." %EXTRA_ARGS%
) else (
    python -m gw_repl.cli setup-drive-bus --root "%~dp0." %EXTRA_ARGS%
)

echo.
pause
