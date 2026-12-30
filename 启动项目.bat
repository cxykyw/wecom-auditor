@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
title 企业微信审批核验平台 - 启动器
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

rem 优先使用绿色包内置 runtime 或项目内 .venv 的 Python；没有则用系统 Python
set "BOOT_PY=%CD%\runtime\python.exe"
if not exist "%BOOT_PY%" set "BOOT_PY=%CD%\.venv\Scripts\python.exe"
if not exist "%BOOT_PY%" set "BOOT_PY=python"

"%BOOT_PY%" "%CD%\scripts\start_mvp.py" %*
if errorlevel 1 pause
