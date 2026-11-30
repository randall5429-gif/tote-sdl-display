@echo off
setlocal
title RSTC SDL and REcom Connection Test
echo.
echo Select the local TCP2TCP feed to test:
echo   1. SDL 1  ^(local 4001, remote 5001^)
echo   2. SDL 2  ^(local 4002, remote 5002^)
echo   3. Randal SDL relay from Test PC ^(incoming 7002, recommended^)
echo.
choice /C 123 /N /M "Choose 1, 2 or 3: "
if errorlevel 3 (
  set "SDL_LABEL=Randal SDL relay"
  set "SDL_MODE=listen"
  set "SDL_PORT=7002"
  set "SDL_REMOTE_PORT=7001"
  set "SDL_WAIT=180"
) else if errorlevel 2 (
  set "SDL_LABEL=SDL 2"
  set "SDL_MODE=client"
  set "SDL_PORT=4002"
  set "SDL_REMOTE_PORT=5002"
  set "SDL_WAIT=20"
) else (
  set "SDL_LABEL=SDL 1"
  set "SDL_MODE=client"
  set "SDL_PORT=4001"
  set "SDL_REMOTE_PORT=5001"
  set "SDL_WAIT=20"
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\test_sdl_udp_connections.ps1" -SdlLabel "%SDL_LABEL%" -SdlMode "%SDL_MODE%" -SdlPort %SDL_PORT% -SdlRemotePort %SDL_REMOTE_PORT% -SdlWaitSeconds %SDL_WAIT%
set "TEST_EXIT=%ERRORLEVEL%"
echo.
if not "%TEST_EXIT%"=="0" echo One or more connection tests failed.
pause
exit /b %TEST_EXIT%
