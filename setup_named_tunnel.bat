@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"

echo ============================================================
echo   gw-repl One-Click Fixed-Domain Named Tunnel Setup
echo ============================================================
echo A Cloudflare browser tab will open if not yet authorized.
echo Just pick your domain and click [Authorize] — everything
echo else (tunnel creation, DNS route, local ingress, hot-switch)
echo happens automatically.
echo.

where py >nul 2>&1
if %errorlevel%==0 (
    py -3 -m gw_repl.cli setup-named-tunnel --root "%~dp0." %*
) else (
    python -m gw_repl.cli setup-named-tunnel --root "%~dp0." %*
)

echo.
pause
