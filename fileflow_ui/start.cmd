@echo off
setlocal
cd /d "%~dp0"
set "RELEASE_VERSION="
if exist "%~dp0VERSION" set /p RELEASE_VERSION=<"%~dp0VERSION"
if defined RELEASE_VERSION (
    if exist "%~dp0dist\%RELEASE_VERSION%\FileFlow.exe" (
        start "" "%~dp0dist\%RELEASE_VERSION%\FileFlow.exe"
        exit /b
    )
    if exist "%~dp0dist\%RELEASE_VERSION%\FileFlow\FileFlow.exe" (
        start "" "%~dp0dist\%RELEASE_VERSION%\FileFlow\FileFlow.exe"
        exit /b
    )
)
if exist "%~dp0dist\2026.12.12\FileFlow.exe" (
    start "" "%~dp0dist\2026.12.12\FileFlow.exe"
    exit /b 0
)
if exist "%~dp0dist\2026.12.1\FileFlow.exe" (
    start "" "%~dp0dist\2026.12.1\FileFlow.exe"
    exit /b
)
if exist "%~dp0dist\window-controls\FileFlow.exe" (
    start "" "%~dp0dist\window-controls\FileFlow.exe"
    exit /b
)
if exist "%~dp0dist\review-fixed\FileFlow.exe" (
    start "" "%~dp0dist\review-fixed\FileFlow.exe"
    exit /b
)
if exist "%~dp0dist\plain-language\FileFlow.exe" (
    start "" "%~dp0dist\plain-language\FileFlow.exe"
    exit /b
)
if exist "%~dp0dist\parallel-stable\FileFlow.exe" (
    start "" "%~dp0dist\parallel-stable\FileFlow.exe"
    exit /b
)
if exist "%~dp0dist\compare-fill\FileFlow.exe" (
    start "" "%~dp0dist\compare-fill\FileFlow.exe"
    exit /b
)
if exist "%~dp0dist\recent-15\FileFlow.exe" (
    start "" "%~dp0dist\recent-15\FileFlow.exe"
    exit /b
)
if exist "%~dp0dist\FileFlow\FileFlow.exe" (
    start "" "%~dp0dist\FileFlow\FileFlow.exe"
    exit /b
)
py -3.9 main.py
if errorlevel 1 (
    echo Please install dependencies with: py -3.9 -m pip install -r requirements.txt
    pause
)
