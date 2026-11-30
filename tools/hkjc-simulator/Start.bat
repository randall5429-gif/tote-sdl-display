@echo off
setlocal
title HKJC Offline Simulator - 11 October 2026
cd /d "%~dp0"
set "SIM_PYTHON=%~dp0..\..\.venv\Scripts\python.exe"
if not exist "%SIM_PYTHON%" (
  echo The project Python environment was not found.
  echo Run the main Tote SDL Display Start.bat once to install it, then try again.
  pause
  exit /b 1
)
echo Offline HKJC simulator. No REcom or upstream capture needed.
echo Close this window or press Ctrl+C to stop. Live tote is unaffected.
"%SIM_PYTHON%" "%~dp0hkjc_simulator.py" --open-browser
if errorlevel 1 pause
endlocal
