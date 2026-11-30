@echo off
setlocal
set "TOTE_SERVER_URL=http://192.0.2.74:8010"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\..\start_vgs_display_client.ps1" -BaseUrl "%TOTE_SERVER_URL%" -SingleMonitorTest
set "LAUNCH_EXIT=%errorlevel%"
echo.
if not "%LAUNCH_EXIT%"=="0" (
  echo The VGS display test did not start. Review the error above.
) else (
  echo Three channel windows were opened in the one-monitor test layout.
)
echo Press any key to close this diagnostic window. The Edge displays will remain open.
pause >nul
exit /b %LAUNCH_EXIT%
