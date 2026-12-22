@echo off
setlocal
cd /d "%~dp0.."
where uv >nul 2>&1
if errorlevel 1 (
    echo Install uv from https://docs.astral.sh/uv/ then reopen Setup.cmd.
    pause
    exit /b 1
)
uv sync --project backend --frozen --no-dev --python 3.12
if errorlevel 1 goto failed
backend\.venv\Scripts\python.exe office\station.py --setup
if errorlevel 1 goto failed
echo Open Start.cmd when ready.
pause
exit /b 0
:failed
echo Station setup failed.
pause
exit /b 1
