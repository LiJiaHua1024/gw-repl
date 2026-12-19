@echo off
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"

where pyw >nul 2>&1
if %errorlevel%==0 (
    start "" pyw -3 -m gw_repl.tray --root "%~dp0."
    exit /b 0
)

where py >nul 2>&1
if %errorlevel%==0 (
    start "" py -3 -m gw_repl.tray --root "%~dp0."
    exit /b 0
)

echo [ERROR] No real Python interpreter found. Run start.bat to diagnose.
pause
