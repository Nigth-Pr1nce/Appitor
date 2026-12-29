@echo off
setlocal
cd /d "%~dp0"
if exist "%~dp0Monitor.exe" (
    start "" "%~dp0Monitor.exe"
) else (
    powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -Command "Start-Process -FilePath 'powershell.exe' -WindowStyle Hidden -ArgumentList '-NoProfile','-STA','-NonInteractive','-ExecutionPolicy','Bypass','-WindowStyle','Hidden','-File','\"%~dp0Monitor.ps1\"'"
)
exit /b 0
