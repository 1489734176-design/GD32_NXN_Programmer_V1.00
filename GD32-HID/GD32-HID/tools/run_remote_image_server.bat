@echo off
setlocal
set PYTHONUTF8=1
cd /d "%~dp0" || exit /b 1
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -B remote_image_server.py %*
    goto done
)
py -3.12 -c "import sqlite3" >nul 2>&1
if errorlevel 1 (
    python -B remote_image_server.py %*
) else (
    py -3.12 -B remote_image_server.py %*
)
:done
exit /b %errorlevel%
