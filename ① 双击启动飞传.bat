@echo off
chcp 936 >nul
title FeiChuan
cd /d "%~dp0"

rem  FeiChuan launcher -- starts the GUI without a console window.
rem  Nothing happened? see:  log file "FeiChuan-run.log" under the log folder
rem  Only ASCII comments here: non-ASCII inside rem lines breaks cmd parsing.

set "PYW="
where pythonw >nul 2>nul && set "PYW=pythonw"
if not defined PYW (
  for /f "delims=" %%D in ('python -c "import sys,os;print(os.path.dirname(sys.executable))" 2^>nul') do set "PYDIR=%%D"
)
if not defined PYW if defined PYDIR if exist "%PYDIR%\pythonw.exe" set "PYW=%PYDIR%\pythonw.exe"

if defined PYW (
  start "" %PYW% "·É´«.py" --port 8765 --pin random --host 47.122.108.103
  exit /b 0
)

echo   [!] pythonw.exe not found - starting with a console window instead.
python "·É´«.py" --port 8765 --pin random --host 47.122.108.103
if errorlevel 1 (
  echo.
  echo   [!] Failed to start. Make sure Python is installed and in PATH.
  pause
)