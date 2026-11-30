@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\..\start_vgs_display_client.ps1" -BaseUrl "http://127.0.0.1:8010" -SingleMonitorTest
if errorlevel 1 (
  echo.
  echo Start the Tote server with Start.bat first, then run this test again.
  pause
)
endlocal
