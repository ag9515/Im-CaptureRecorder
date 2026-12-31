@echo off
setlocal
cd /d "%~dp0"
title Im CaptureRecorder - Setup

echo ==================================================
echo    Im CaptureRecorder setup  (run once)
echo ==================================================
echo.

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY goto nopython
%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>nul || goto nopython

echo [1/3] Installing Python package (PyAudioWPatch)...
%PY% -m pip install --upgrade pip >nul
%PY% -m pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo [!] Package install failed. Check your internet connection and run setup.bat again.
  pause
  exit /b 1
)

echo.
echo [2/3] Checking FFmpeg...
if exist "%~dp0ffmpeg.exe" goto ffok
where ffmpeg >nul 2>nul && goto ffok
if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe" goto ffok
echo FFmpeg not found - installing with winget (Gyan.FFmpeg)...
where winget >nul 2>nul || goto nowinget
winget install -e --id Gyan.FFmpeg --accept-source-agreements --accept-package-agreements
if errorlevel 1 goto nowinget

:ffok
echo FFmpeg OK.
echo.
echo [3/3] Self-test (GPU encoders, monitors, audio devices)...
echo.
%PY% recorder.py --selftest
echo.
echo ==================================================
echo  Done!  Double-click start.bat to run Im CaptureRecorder.
echo ==================================================
pause
exit /b 0

:nopython
echo [!] Python 3.9 or newer was not found.
echo     Install it from https://www.python.org/downloads/
echo     IMPORTANT: tick "Add python.exe to PATH" on the first install screen.
echo     Then run setup.bat again.
start "" https://www.python.org/downloads/
pause
exit /b 1

:nowinget
echo.
echo [!] Could not install FFmpeg automatically.
echo     1. Open https://www.gyan.dev/ffmpeg/builds/
echo     2. Download "ffmpeg-release-full" (.7z or .zip)
echo     3. Copy bin\ffmpeg.exe into this folder (next to recorder.py)
start "" https://www.gyan.dev/ffmpeg/builds/
pause
exit /b 1
