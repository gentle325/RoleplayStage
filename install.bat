@echo off
setlocal
cd /d "%~dp0"

set "PY=python"
where py >nul 2>nul && set "PY=py"

echo [1/4] Setting up virtual environment (.venv)...
if exist ".venv\Scripts\python.exe" goto :havevenv
%PY% -m venv .venv || goto :fail
:havevenv

echo [2/4] Upgrading pip...
".venv\Scripts\python.exe" -m pip install --upgrade pip || echo       (pip upgrade skipped, continuing)

echo [3/4] Installing dependencies...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if not errorlevel 1 goto :config
echo       dependency install failed (offline?). Checking .venv...
".venv\Scripts\python.exe" -c "import PIL" 2>nul
if not errorlevel 1 (
    echo       WARNING: PyPI unreachable, but Pillow is already present in .venv - continuing.
    goto :config
)
goto :fail

:config
echo [4/4] Creating config.json from config.example.json (if missing)...
if not exist "config.json" (
    copy /y "config.example.json" "config.json" >nul
    echo       created config.json - edit it to connect a real LLM.
) else (
    echo       config.json already exists - left untouched.
)

:done
echo.
echo Done. Launch with:
echo   .venv\Scripts\python.exe roleplay_stage.py
echo   (or double-click run.bat)
pause
exit /b 0

:fail
echo.
echo Install FAILED - see the error above.
pause
exit /b 1
