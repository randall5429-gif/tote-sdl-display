@echo off
setlocal
rem Fullscreen displays are opened separately with Start VGS Displays.bat.
set "TOTE_LAUNCH_DISPLAYS=0"
rem Our window reads the capture-forwarder's local bus, not REcom-rendered UDP.
if not defined TOTE_DISPLAY_SOURCE set "TOTE_DISPLAY_SOURCE=upstream"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_server.ps1"
endlocal
