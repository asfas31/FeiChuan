@echo off
chcp 936 >nul
title FeiChuan
cd /d "%~dp0"

rem ============================================================
rem  飞传启动器（全 GUI 启动，不弹控制台窗口）
rem  优先用 pythonw.exe；找不到才退回 python.exe（会带一个黑窗口）
rem  启动没反应？看 日志\飞传-运行日志.txt
rem ============================================================

set "PYW="
for %%P in (pythonw.exe) do if not defined PYW set "PYW=%%~$PATH:P"
if not defined PYW (
  for /f "delims=" %%D in ('python -c "import sys,os;print(os.path.dirname(sys.executable))" 2^>nul') do set "PYDIR=%%D"
)
if not defined PYW if defined PYDIR if exist "%PYDIR%\pythonw.exe" set "PYW=%PYDIR%\pythonw.exe"

if defined PYW (
  start "" "%PYW%" 飞传.py --port 8765 --pin random --host 47.122.108.103
  exit /b 0
)

echo   未找到 pythonw.exe，改用 python.exe 启动（会有控制台窗口）
python 飞传.py --port 8765 --pin random --host 47.122.108.103
if errorlevel 1 (
  echo.
  echo   [!] 启动失败：请确认已安装 Python 并已加入 PATH
  pause
)