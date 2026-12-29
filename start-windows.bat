@echo off
cd /d "%~dp0"
if exist "%~dp0Monitor.exe" (
    start "" "%~dp0Monitor.exe"
) else if exist "%~dp0dist\MonitorLink\MonitorLink.exe" (
    start "" "%~dp0dist\MonitorLink\MonitorLink.exe"
) else if exist "%~dp0MonitorLink\MonitorLink.exe" (
    start "" "%~dp0MonitorLink\MonitorLink.exe"
) else (
    powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "%~dp0run-windows.ps1"
)
exit /b 0
