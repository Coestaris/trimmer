@echo off
cd /d "%~dp0"

:: Check that Python is installed
python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo Python is not installed. Please visit https://www.python.org/downloads/ to download and install Python.
    pause
    exit /b
)

:: Check that FFmpeg is installed
ffmpeg -version >nul 2>&1
if %errorlevel% neq 0 (
    echo FFmpeg is not installed. Please visit https://ffmpeg.org/download.html to download and install FFmpeg.
    pause
    exit /b
)

:: Create the environment if needed
if not exist .venv (
    python -m venv .venv
    call .venv\Scripts\activate
    pip install -r requirements.txt
)

call .venv\Scripts\activate
start "" pythonw.exe __main__.py --remux-tool %*
