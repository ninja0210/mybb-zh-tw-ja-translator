@echo off
chcp 65001 >nul
cd /d "%~dp0"
python translator.py
echo.
pause
