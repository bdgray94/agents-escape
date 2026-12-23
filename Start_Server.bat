@echo off
setlocal
title Agent's Escape - World Server (Local)

cd /d "%~dp0server"

:: Locate Python (prefer py -3, fallback to python)
set "PY_CMD="
where py >nul 2>nul && set "PY_CMD=py -3"
if "%PY_CMD%"=="" (
    where python >nul 2>nul && set "PY_CMD=python"
)
if "%PY_CMD%"=="" (
    echo [ERROR] Python 3.12+ was not found on PATH.
    echo Please install Python from https://www.python.org/downloads/ and check "Add python.exe to PATH".
    pause
    exit /b 1
)

:: First-run automatic virtual environment & dependency setup
if not exist ".venv\Scripts\python.exe" (
    echo [Setup] Creating Python virtual environment...
    %PY_CMD% -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
    echo [Setup] Installing server dependencies...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip -q
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies.
        pause
        exit /b 1
    )
)

set "HOST_DISPLAY=%AE_HOST%"
if "%HOST_DISPLAY%"=="" set "HOST_DISPLAY=127.0.0.1"

echo.
echo ============================================================
echo   Agent's Escape - Authoritative World Server
echo   Game WebSocket : ws://%HOST_DISPLAY%:8765/game/ws
echo   Observer Mode  : http://%HOST_DISPLAY%:8766/observer
echo   Press Ctrl+C to save a clean SQLite checkpoint and stop.
echo ============================================================
echo.

".venv\Scripts\python.exe" run_server.py

echo.
echo Server stopped.
pause
