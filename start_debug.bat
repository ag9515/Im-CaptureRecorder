@echo off
rem Runs Im CaptureRecorder with a console window so error messages are visible.
cd /d "%~dp0"
set "PY=python"
where py >nul 2>nul && set "PY=py -3"
%PY% recorder.py
echo.
echo (exit code %errorlevel%)  Log file: recorder.log
pause
