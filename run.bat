@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo No .venv found - run install.bat first.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" roleplay_stage.py %*
pause
