@echo off
cd /d "%~dp0"
powershell -ExecutionPolicy Bypass -NoProfile -File "%~dp0start.ps1"
echo.
echo App is running. Close this window's two other popups (ngrok / Flask) to stop it.
pause
