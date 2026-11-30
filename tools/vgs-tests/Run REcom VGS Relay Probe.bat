@echo off
setlocal
title RSTC REcom UDP 1236 to Old-VGS 1235 Relay

echo Run this UDP relay on the VGS PC only.
echo Keep the old VGS open and listening on UDP port 1235.
echo Stop REcomDC before installing the prepared port-1236 configuration.
echo Start this relay BEFORE restarting REcomDC.
echo The relay forwards REcom UDP datagrams unchanged to old VGS.
echo.

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0recom_vgs_relay_probe.ps1" -ListenPort 1236 -VgsHost 192.0.2.74 -VgsPort 1235 -DurationSeconds 600 -OutputDirectory "%~dp0..\..\data\recom-udp-relay-probe"
set "RELAY_EXIT=%ERRORLEVEL%"

echo.
if not "%RELAY_EXIT%"=="0" echo Relay ended with exit code %RELAY_EXIT%.
pause
endlocal
