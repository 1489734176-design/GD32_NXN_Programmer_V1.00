@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" remote_image_server.py %*
) else (
    py -3.12 remote_image_server.py %*
)
if errorlevel 1 (
    pause
    exit /b 1
)
