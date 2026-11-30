@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
for %%I in ("%~dp0..") do set "root=%%~fI"
set "venv=%root%\.venv\Scripts"
if exist "%root%\.venv-path" set /p "venv=" < "%root%\.venv-path"
if not exist "%venv%\python.exe" (
    >&2 echo Run 01-install.cmd before starting the EasyColab MCP Server.
    exit /b 1
)
"%venv%\python.exe" -B "%~dp0mcp_server.py"
exit /b %errorlevel%
