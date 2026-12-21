@echo off
setlocal
cd /d "%~dp0"

echo ========================================================
echo   Cutting Room (Streamer Edition) - One-Time Setup
echo ========================================================
echo.

:: 1. Find Python 3.11+
set "PY="
for %%V in (3.13 3.12 3.11) do (
    if not defined PY (
        py -%%V -c "import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)" >nul 2>&1 && set "PY=py -%%V"
    )
)
if not defined PY (
    python -c "import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)" >nul 2>&1 && set "PY=python"
)
if not defined PY (
    echo [!] Python 3.11 or newer was not found.
    echo     Install Python 3.12 or 3.13 from https://www.python.org/downloads/
    echo     (Make sure to check "Add python.exe to PATH" during install.)
    echo.
    pause
    exit /b 1
)
echo [OK] Found Python: %PY%

:: 2. Check ffmpeg
where ffmpeg >nul 2>&1
if errorlevel 1 (
    echo.
    echo [!] FFmpeg was not found on PATH. Cutting Room needs FFmpeg to render videos.
    where winget >nul 2>&1
    if not errorlevel 1 (
        echo     Installing FFmpeg automatically via winget...
        winget install -e --id Gyan.FFmpeg --accept-source-agreements --accept-package-agreements
        echo.
        echo     If FFmpeg just finished installing, close and re-run setup.cmd so Windows picks up the new PATH.
    ) else (
        echo     Download FFmpeg from https://www.gyan.dev/ffmpeg/builds/ and add its bin folder to PATH.
    )
    echo.
) else (
    echo [OK] Found FFmpeg
)

:: 3. Create .venv & install Python packages
if not exist ".venv\Scripts\python.exe" (
    echo.
    echo Creating local virtual environment in .venv ...
    %PY% -m venv .venv
    if errorlevel 1 (
        echo [!] Failed to create virtual environment.
        pause
        exit /b 1
    )
)

echo.
echo Installing dependencies (faster-whisper, google-genai, Pillow, numpy)...
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>&1
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo [!] Package install failed. Check your internet connection and re-run setup.cmd.
    pause
    exit /b 1
)

echo.
echo ========================================================
echo   Setup complete! Launching Cutting Room...
echo ========================================================
echo.
call "%~dp0Cutting Room.cmd"
