@echo off
setlocal
cd /d "%~dp0.."
if not exist "backend\.venv\Scripts\python.exe" (
    echo Run Setup.cmd first.
    pause
    exit /b 1
)
echo Open http://127.0.0.1:8765 after the station starts. Press Ctrl+C to stop.
backend\.venv\Scripts\python.exe office\station.py
if errorlevel 1 pause
