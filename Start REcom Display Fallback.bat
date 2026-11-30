@echo off
setlocal
rem Roll back the display source only; do not stop or reconfigure the proxy.
set "TOTE_DISPLAY_SOURCE=recom"
call "%~dp0Start.bat"
endlocal
