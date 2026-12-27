@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 东东视频下载工具箱 v2.1 - 备用启动模式

if exist "runtime\python.exe" (
    set "PY_BIN=%~dp0runtime\python.exe"
    goto :check_deps
)

if exist ".venv\Scripts\python.exe" (
    set "PY_BIN=%~dp0.venv\Scripts\python.exe"
    goto :check_deps
)

echo [1/2] 未检测到内置运行环境，正在启动备用环境安装...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launcher\bootstrap.ps1"
if errorlevel 1 (
    echo [!] 环境安装未能完成，建议改用【东东视频下载工具箱-v2.1-全离线安装程序.exe】。
    pause
    exit /b 1
)
set "PY_BIN=%~dp0runtime\python.exe"

:check_deps
"%PY_BIN%" -c "import fastapi,uvicorn,yt_dlp,openpyxl,python_multipart,deno,imageio_ffmpeg,certifi" >nul 2>nul
if errorlevel 1 (
    echo [!] 正在补齐运行组件...
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launcher\bootstrap.ps1"
)

echo [2/2] 正在启动【东东视频下载工具箱 v2.1】 http://127.0.0.1:8765 ...
set "APP_MODE=1"
set "PYTHONUTF8=1"
"%PY_BIN%" -m uvicorn app.main:app --host 127.0.0.1 --port 8765
pause
