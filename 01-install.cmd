@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\install.ps1" %*
set "result=%errorlevel%"
if not "%result%"=="0" if not defined EASYCOLAB_NO_PAUSE pause
exit /b %result%
