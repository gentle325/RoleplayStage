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

echo [3/4] Installing dependencies (PySide6 + Pillow)...
set "EXTRA="
set "WHAT=PySide6 + Pillow"
rem  install.bat rembg       -> CPU cutouts
rem  install.bat rembg-gpu   -> CUDA cutouts (needs matching CUDA/cuDNN)
rem  install.bat rembg gpu   -> same as rembg-gpu
if /i "%~1"=="rembg" set "EXTRA=rembg[cpu]"
if /i "%~1"=="rembg-gpu" set "EXTRA=rembg[gpu]"
if /i "%~1"=="rembg" if /i "%~2"=="gpu" set "EXTRA=rembg[gpu]"
if not "%EXTRA%"=="" set "WHAT=%WHAT% + background removal (%EXTRA%)"
echo       installing: %WHAT%
".venv\Scripts\python.exe" -m pip install -r requirements.txt %EXTRA%
if not errorlevel 1 goto :done
echo       dependency install failed (offline?). Checking .venv...
".venv\Scripts\python.exe" -c "import PySide6, PIL" 2>nul
if not errorlevel 1 (
    echo       WARNING: PyPI unreachable, but PySide6/Pillow are already present - continuing.
    goto :done
)
goto :fail

:done
echo [4/4] Seeding config.json (first run only)...
if not exist "config.json" (
    copy /y "config.example.json" "config.json" >nul
    echo       config.json created from the example - edit backend,
    echo       base_url and model to point at your LLM server.
) else (
    echo       config.json already present - leaving your copy alone.
)
rem NOTE: no parentheses inside this block - cmd would end the block early
if not "%EXTRA%"=="" (
    echo.
    echo   Background removal: pick CPU or GPU with the "Device:" box next to
    echo   "Remove bg" in the Card Maker - config.json key "segmentation_device".
    echo   The ~1 GB model downloads ONCE PER USER into
    echo   %%USERPROFILE%%\.rembg\models\bria-rmbg\ - every install on this
    echo   machine reuses it, so a new .venv needs no re-download.
)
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
