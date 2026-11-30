@echo off
setlocal DisableDelayedExpansion
title REcom Upstream Capture and Forward
echo This is an opt-in INLINE proxy, not passive network capture.
echo It does not start REcom or modify its configuration.
echo When REcom uses this proxy, closing this window disconnects REcom.
echo Restore or stop REcom before closing the proxy.
choice /C YN /N /M "Start local capture-forwarder? [Y/N] "
if errorlevel 2 exit /b 0
call "%~dp0RunPython.bat" "%~dp0capture_proxy.py" run --confirm-inline
set "CAPTURE_EXITCODE=%ERRORLEVEL%"
if not "%CAPTURE_NO_PAUSE%"=="1" pause
endlocal & exit /b %CAPTURE_EXITCODE%
