@echo off
setlocal
cd /d "%~dp0.."
python -m window.app
if errorlevel 1 pause
