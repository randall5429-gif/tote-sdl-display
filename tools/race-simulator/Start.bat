@echo off
setlocal
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_race_simulator.ps1" %*
if errorlevel 1 (
  echo.
  echo Race simulator failed to start.
  pause
)
endlocal
