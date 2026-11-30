@echo off
setlocal
set "TOTE_SERVER_URL=http://192.0.2.74:8010"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_vgs_display_client.ps1" -BaseUrl "%TOTE_SERVER_URL%"
if errorlevel 1 (
  echo.
  echo Check that Start.bat is running on the VGS PC and that TCP port 8010 is allowed through its Windows Firewall.
  pause
)
endlocal
