@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"

where py >nul 2>&1
if %errorlevel%==0 (
    echo Using: py -3 -m gw_repl.cli start --root "%~dp0."
    py -3 -m gw_repl.cli start --root "%~dp0."
    goto :end
)

for /f "delims=" %%I in ('where python 2^>nul') do (
    echo %%I | findstr /I "WindowsApps" >nul
    if errorlevel 1 (
        echo Using: %%I -m gw_repl.cli start --root "%~dp0."
        "%%I" -m gw_repl.cli start --root "%~dp0."
        goto :end
    )
)

echo [ERROR] No real Python interpreter found in PATH.

:end
echo.
echo [gw-repl exited with code %errorlevel%]
pause
