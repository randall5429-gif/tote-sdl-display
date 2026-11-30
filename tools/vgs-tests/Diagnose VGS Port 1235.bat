@echo off
setlocal
title Diagnose VGS Port 1235

echo VGS / REcom TCP and UDP port 1235 diagnostic
echo Run this while the ORIGINAL REcom configuration and old VGS are working.
echo This command only reads connection state; it changes nothing.
echo.

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0diagnose_vgs_port_1235.ps1"

echo.
echo Take a screenshot or copy all rows above.
pause
endlocal
