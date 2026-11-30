@echo off
setlocal DisableDelayedExpansion
rem Always use our PRIVATE runtime, never a copied venv, PATH, or the Python launcher.
set "CAPTURE_PYTHON=%~dp0runtime\python.exe"
if not exist "%CAPTURE_PYTHON%" (
  echo ERROR: The bundled runtime is missing. Copy the entire capture folder,
  echo including its runtime subfolder, or extract the portable ZIP again.
  exit /b 1
)
"%CAPTURE_PYTHON%" -B -u %*
set "CAPTURE_EXITCODE=%ERRORLEVEL%"
endlocal & exit /b %CAPTURE_EXITCODE%
