@echo off
rem clawlite - runs as SYSTEM at end of setup, before first logon
if not exist C:\ClawSetup\logs mkdir C:\ClawSetup\logs
powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\ClawSetup\setup-system.ps1 >> C:\ClawSetup\logs\setupcomplete.log 2>&1
exit /b 0
