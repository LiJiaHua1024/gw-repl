@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ============================================
echo   gw-repl One-Click Setup
echo ============================================
echo Target workspace: %cd%
echo.

set "PY_CMD="
where py >nul 2>&1
if %errorlevel%==0 (
    set "PY_CMD=py -3"
) else (
    for /f "delims=" %%I in ('where python 2^>nul') do (
        echo %%I | findstr /I "WindowsApps" >nul
        if errorlevel 1 (
            set "PY_CMD="%%I""
            goto :found_py
        )
    )
)

:found_py
if "%PY_CMD%"=="" (
    echo [ERROR] No real Python 3.10+ interpreter found in PATH.
    echo Please install Python 3.10+ from https://www.python.org/downloads/ and retry.
    pause
    exit /b 1
)

echo [1/4] Using Python: %PY_CMD%
echo [2/4] Installing gw-repl with system tray support...
%PY_CMD% -m pip install -e ".[tray]"
if errorlevel 1 (
    echo [ERROR] pip install failed.
    pause
    exit /b 1
)

echo.
echo [3/4] Initializing workspace config and dynamic SKILL.md...
%PY_CMD% -m gw_repl.cli init --root "%cd%"
if errorlevel 1 (
    echo [ERROR] gw-repl init failed.
    pause
    exit /b 1
)

echo.
echo [4/4] Running diagnostics...
%PY_CMD% -m gw_repl.cli doctor --root "%cd%"

echo.
echo ============================================
echo   Setup complete!
echo   Generated Skill: %cd%\skills\gw-repl\SKILL.md
echo   Next: Tell Gemini Work to read and save that SKILL.md,
echo         then double-click start_tray.bat to run in the tray.
echo ============================================
set /p LAUNCH="Launch gw-repl in the system tray now? [Y/n]: "
if /I "%LAUNCH%"=="n" exit /b 0
call "%~dp0start_tray.bat"
