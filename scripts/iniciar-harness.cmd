@echo off
rem Double-click to start My Harness and open its screen in your browser.
rem Backend, model and the rest come from the .env file in the project folder (see .env.example).
cd /d "%~dp0.."
title My Harness
uv run --locked --extra visual issue-brief-harness --open
echo.
echo The harness stopped. Press any key to close this window.
pause >nul
