@echo off
setlocal
title Agent's Escape - World Server (Local)
set "AE_SUPERVISED=1"

:run_loop
cd /d "%~dp0"

:: Auto-update from GitHub before starting (set AE_SKIP_UPDATE=1 to skip)
set "OLD_HEAD="
set "NEW_HEAD="
if not "%AE_SKIP_UPDATE%"=="1" (
    if exist ".git" (
        where git >nul 2>nul
        if not errorlevel 1 (
            echo [Update] Checking GitHub for latest updates...
            for /f "delims=" %%H in ('git rev-parse HEAD 2^>nul') do set "OLD_HEAD=%%H"
            git pull --ff-only
            if errorlevel 1 (
                echo [Update] Warning: git pull failed ^(offline or local edits^). Starting with current files.
            ) else (
                for /f "delims=" %%H in ('git rev-parse HEAD 2^>nul') do set "NEW_HEAD=%%H"
            )
            echo.
        )
    )
)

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
) else (
    if not "%OLD_HEAD%"=="" if not "%NEW_HEAD%"=="" if not "%OLD_HEAD%"=="%NEW_HEAD%" (
        git -C "%~dp0" diff --name-only "%OLD_HEAD%" "%NEW_HEAD%" | findstr /i "server/requirements.txt" >nul
        if not errorlevel 1 (
            echo [Update] requirements.txt changed - updating server dependencies...
            ".venv\Scripts\python.exe" -m pip install -r requirements.txt -q
        )
    )
)

set "HOST_DISPLAY=%AE_HOST%"
if "%HOST_DISPLAY%"=="" set "HOST_DISPLAY=127.0.0.1"

echo.
echo ============================================================
echo   Agent's Escape - Authoritative World Server
echo   Game WebSocket : ws://%HOST_DISPLAY%:8765/game/ws
echo   Web Play (UI)  : http://%HOST_DISPLAY%:8765/play
echo   Observer Mode  : http://%HOST_DISPLAY%:8766/observer
echo   Press Ctrl+C to save a clean SQLite checkpoint and stop.
echo ============================================================
echo.

".venv\Scripts\python.exe" run_server.py
set "SERVER_EXIT=%ERRORLEVEL%"

if "%SERVER_EXIT%"=="42" (
    echo.
    echo ============================================================
    echo   [Reboot] Update ^& Reboot requested from Observer UI.
    echo   Pulling latest changes from GitHub and restarting...
    echo ============================================================
    echo.
    timeout /t 1 /nobreak >nul
    goto :run_loop
)

echo.
echo Server stopped ^(exit code %SERVER_EXIT%^).
pause
