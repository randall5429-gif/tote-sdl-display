@echo off
setlocal
title RSTC REcom UDP Direct Feed Probe - Port 1235

echo UDP DIRECT FEED TEST ON THE VGS PC ONLY.
echo.
echo This briefly replaces the old VGS UDP listener on port 1235.
echo Keep the ORIGINAL REcom01.cfg unchanged.
echo Close the old VGS before starting this probe.
echo Keep REcomDC running; no restart is required.
echo After the test, close the probe and reopen the old VGS.
echo.

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0recom_udp_probe.ps1" -Port 1235 -DurationSeconds 120 -OutputDirectory "%~dp0..\..\data\recom-udp-probe"
set "PROBE_EXIT=%ERRORLEVEL%"

echo.
if not "%PROBE_EXIT%"=="0" echo Probe ended with exit code %PROBE_EXIT%.
pause
endlocal
