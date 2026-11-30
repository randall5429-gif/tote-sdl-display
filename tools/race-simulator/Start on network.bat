@echo off
setlocal
cd /d "%~dp0"
rem Same as Start.bat, but other devices on the network can open the control
rem panel and TVs (the panel has no login, so only use this on a trusted LAN).
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_race_simulator.ps1" -Network %*
if errorlevel 1 (
  echo.
  echo Race simulator failed to start.
  pause
)
endlocal
