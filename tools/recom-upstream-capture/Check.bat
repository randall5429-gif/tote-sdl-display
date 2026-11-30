@echo off
setlocal DisableDelayedExpansion
call "%~dp0RunPython.bat" "%~dp0capture_proxy.py" check
set "CAPTURE_EXITCODE=%ERRORLEVEL%"
if not "%CAPTURE_NO_PAUSE%"=="1" pause
endlocal & exit /b %CAPTURE_EXITCODE%
