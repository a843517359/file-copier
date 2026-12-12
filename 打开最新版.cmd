@echo off
setlocal
if not exist "%~dp0fileflow_ui\start.cmd" (
    echo FileFlow launcher was not found in fileflow_ui.
    pause
    exit /b 1
)
call "%~dp0fileflow_ui\start.cmd"
exit /b %errorlevel%
