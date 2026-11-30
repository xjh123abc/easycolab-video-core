@echo off
setlocal
chcp 65001 >nul
set "venv=%~dp0.venv\Scripts"
if exist "%~dp0.venv-path" set /p "venv=" < "%~dp0.venv-path"
if exist "%venv%\python.exe" goto launch
echo Run 01-install.cmd first.
if not defined EASYCOLAB_NO_PAUSE pause
exit /b 1
:launch
"%venv%\python.exe" -B "%~dp0tools\canvas.py" %*
set "result=%errorlevel%"
if not "%result%"=="0" if not defined EASYCOLAB_NO_PAUSE pause
exit /b %result%
