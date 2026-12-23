@echo off
setlocal
title Agent's Escape - World Server (LAN / Mobile)

set "AE_HOST=0.0.0.0"

echo [LAN Mode] Binding on 0.0.0.0 so other devices on Wi-Fi or Tailscale can connect.
for /f "tokens=2 delims=:" %%A in ('ipconfig ^| findstr /i "IPv4"') do (
    echo   Detected local IP:%%A
)
echo.

call "%~dp0Start_Server.bat"
