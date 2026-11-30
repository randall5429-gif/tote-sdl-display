@echo off
setlocal DisableDelayedExpansion
title Prepare NEW REcom Capture Configuration - Does Not Activate
set "CAPTURE_RECOM_CFG=%~1"
if not defined CAPTURE_RECOM_CFG (
  echo Enter the full path of the ACTUAL REcom01.cfg, or drag that file onto this BAT.
  set /p "CAPTURE_RECOM_CFG=REcom config path: "
)
set "CAPTURE_RECOM_CFG=%CAPTURE_RECOM_CFG:"=%"
if not defined CAPTURE_RECOM_CFG (
  echo No configuration selected. Nothing changed.
  exit /b 1
)
echo Creates a NEW candidate in this tools folder; does not edit the original.
echo If the candidate exists, it refuses to overwrite it.
call "%~dp0RunPython.bat" "%~dp0capture_proxy.py" prepare-config "%CAPTURE_RECOM_CFG%" "%~dp0REcom01-capture-candidate.cfg"
set "CAPTURE_EXITCODE=%ERRORLEVEL%"
if not "%CAPTURE_NO_PAUSE%"=="1" pause
endlocal & exit /b %CAPTURE_EXITCODE%
