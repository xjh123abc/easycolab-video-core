@echo off
setlocal
chcp 65001 >nul
set "venv=%~dp0.venv\Scripts"
if exist "%~dp0.venv-path" set /p "venv=" < "%~dp0.venv-path"
if exist "%venv%\pythonw.exe" goto launch
echo Run 01-install.cmd first.
if not defined EASYCOLAB_NO_PAUSE pause
exit /b 1
:launch
if not defined EASYCOLAB_GPU_STATE_DIR set "EASYCOLAB_GPU_STATE_DIR=%~dp0data\gpu-state"
pushd "%~dp0client" || exit /b 1
start "" "%venv%\pythonw.exe" -B "%~dp0client\scripts\gpu_protection_center.py"
set "result=%errorlevel%"
popd
exit /b %result%
