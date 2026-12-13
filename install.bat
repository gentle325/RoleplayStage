@echo off
setlocal
cd /d "%~dp0"

set "PY=python"
where py >nul 2>nul && set "PY=py"

echo [1/3] Setting up virtual environment (.venv)...
if exist ".venv\Scripts\python.exe" goto :havevenv
%PY% -m venv .venv || goto :fail
:havevenv

echo [2/3] Upgrading pip...
".venv\Scripts\python.exe" -m pip install --upgrade pip || echo       (pip upgrade skipped, continuing)

echo [3/3] Installing dependencies...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if not errorlevel 1 goto :done
echo       dependency install failed (offline?). Checking .venv...
".venv\Scripts\python.exe" -c "import PIL" 2>nul
if not errorlevel 1 (
    echo       WARNING: PyPI unreachable, but Pillow is already present in .venv - continuing.
    goto :done
)
goto :fail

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
