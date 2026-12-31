@echo off
rem 5-second test recording (no sound). Result: _test_record_log.txt and test_recording\
cd /d "%~dp0"
set "PY="
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%~D\python.exe" set "PY=%%~D\python.exe"
if not defined PY set "PY=python"
"%PY%" -X utf8 recorder.py --test-record 5 --quiet > "%~dp0_test_record_log.txt" 2>&1
