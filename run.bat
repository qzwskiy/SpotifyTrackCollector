@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "PYTHON=.venv\Scripts\python.exe"
set "NEED_SETUP=0"

if not exist "%PYTHON%" (
    set "NEED_SETUP=1"
) else (
    "%PYTHON%" -c "import sys, yt_dlp, PIL, requests, imageio_ffmpeg; from yt_dlp.version import __version__ as v; p=tuple(int(x) for x in v.split('.')[:3]); raise SystemExit(0 if sys.version_info >= (3, 11) and p >= (2026, 12, 12) else 1)" >nul 2>&1
    if errorlevel 1 set "NEED_SETUP=1"
)

if "%NEED_SETUP%"=="1" (
    echo [setup] Preparing Python 3.11+ environment with yt-dlp and ffmpeg...
    if exist ".venv" rmdir /s /q ".venv"
    call :create_venv
    if errorlevel 1 (
        echo [error] Python 3.11+ not found. Install Python 3.12 from https://www.python.org/downloads/
        echo [error] or install uv ^(https://docs.astral.sh/uv/^) and run run.bat again.
        pause
        exit /b 1
    )
    echo [setup] Installing dependencies...
    "%PYTHON%" -m pip install --upgrade pip >nul 2>&1
    "%PYTHON%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [error] Failed to install dependencies.
        pause
        exit /b 1
    )
)

"%PYTHON%" spotify_downloader.py %*
set "RC=%ERRORLEVEL%"
if "%~1"=="" pause
exit /b %RC%

:create_venv
set "UV_EXE="
where uv >nul 2>&1
if not errorlevel 1 set "UV_EXE=uv"
if not defined UV_EXE if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"
if defined UV_EXE (
    call "%UV_EXE%" venv --python 3.12 --seed .venv
    if not errorlevel 1 if exist "%PYTHON%" exit /b 0
    if exist ".venv" rmdir /s /q ".venv"
)

for %%V in (3.14 3.13 3.12 3.11) do (
    py -%%V -c "import sys" >nul 2>&1
    if not errorlevel 1 (
        if exist ".venv" rmdir /s /q ".venv"
        py -%%V -m venv .venv
        if not errorlevel 1 if exist "%PYTHON%" exit /b 0
    )
)

python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if not errorlevel 1 (
    if exist ".venv" rmdir /s /q ".venv"
    python -m venv .venv
    if not errorlevel 1 if exist "%PYTHON%" exit /b 0
)
exit /b 1
