@echo off
cd /d "%~dp0"
set "PYW="
for %%P in (pyw.exe pythonw.exe) do if not defined PYW for /f "delims=" %%W in ('where %%P 2^>nul') do if not defined PYW set "PYW=%%W"
if not defined PYW if exist "%LOCALAPPDATA%\Programs\Python\Launcher\pyw.exe" set "PYW=%LOCALAPPDATA%\Programs\Python\Launcher\pyw.exe"
if not defined PYW for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%~D\pythonw.exe" set "PYW=%%~D\pythonw.exe"
if not defined PYW (
  echo Python not found. Run setup.bat first.
  pause
  exit /b 1
)
start "" "%PYW%" "%~dp0recorder.py"
