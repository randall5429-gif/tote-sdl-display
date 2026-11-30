@echo off
setlocal DisableDelayedExpansion
title REcom Upstream Capture - Local Tests Only
echo Tests use only temporary files and dummy loopback servers, NEVER the tote hosts.
call "%~dp0RunPython.bat" "%~dp0test_capture_proxy.py" -v
set "CAPTURE_EXITCODE=%ERRORLEVEL%"
if not "%CAPTURE_EXITCODE%"=="0" goto done
call "%~dp0RunPython.bat" "%~dp0test_display_publisher.py" -v
set "CAPTURE_EXITCODE=%ERRORLEVEL%"
if not "%CAPTURE_EXITCODE%"=="0" goto done
call "%~dp0RunPython.bat" "%~dp0test_portable_setup.py" -v
set "CAPTURE_EXITCODE=%ERRORLEVEL%"
:done
if not "%CAPTURE_NO_PAUSE%"=="1" pause
endlocal & exit /b %CAPTURE_EXITCODE%
