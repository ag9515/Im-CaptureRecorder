@echo off
rem 5-second test recording of a 1280x720 region in the middle of the main monitor, with the border window shown.
rem Result: _test_region_log.txt and test_recording\
cd /d "%~dp0"
set "PY="
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%~D\python.exe" set "PY=%%~D\python.exe"
if not defined PY set "PY=python"
"%PY%" -X utf8 recorder.py --test-record 5 --quiet --region 1080,360,1280,720 --frame > "%~dp0_test_region_log.txt" 2>&1
