@echo off
title Im CaptureRecorder - automatic install
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0auto_install.ps1"
