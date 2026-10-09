@echo off
chcp 936 >nul
title FeiChuan
cd /d "%~dp0"
echo.
echo   ============================================
echo      FeiChuan - LAN File Transfer Station
echo   ============================================
echo.
echo   A GUI window will open. Close it to stop sharing.
echo.
python ·É´«.py --port 8765 --pin random --host 47.122.108.103
if errorlevel 1 (
  echo.
  echo   [!] Failed to start. Check that Python is installed.
  pause
)