@echo off
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
    set "PY=.venv\Scripts\python.exe"
) else (
    where py >nul 2>&1 && (set "PY=py -3") || (set "PY=python")
)

"%PY%" cr.py ui %*
if errorlevel 1 (
    echo.
    echo Cutting Room exited with an error. If you haven't run setup.cmd yet, double-click setup.cmd first.
    pause
)
