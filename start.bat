@echo off
setlocal
chcp 65001 >nul
title 听记 LocalScribe - 启动
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
py -3.11 "app\check_env.py"
if errorlevel 1 goto :END
py -3.11 "app\server.py" %*
:END
pause
