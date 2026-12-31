@echo off
rem Optional: builds a single ImCaptureRecorder.exe (no Python needed to run it afterwards).
cd /d "%~dp0"
set "PY=python"
where py >nul 2>nul && set "PY=py -3"
%PY% -m pip install pyinstaller PyAudioWPatch
%PY% -m PyInstaller --noconfirm --onefile --windowed --name ImCaptureRecorder --icon assets\icon.ico recorder.py
echo.
echo Done: dist\ImCaptureRecorder.exe
echo Keep FFmpeg installed, or put ffmpeg.exe next to ImCaptureRecorder.exe.
pause
