@echo off
chcp 65001 >nul
title 停止企业微信审批核验平台
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*app.cli serve*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
echo 已停止本地核验平台服务。
timeout /t 2 >nul
