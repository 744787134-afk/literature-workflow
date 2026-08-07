@echo off
chcp 65001 >nul
cd /d C:\Users\admin\literature-workflow

rem ---- 单实例保护：检查锁文件 ----
set LOCK_FILE=F:\literature-workflow-data\daemon.lock
if exist "%LOCK_FILE%" (
    echo [%date% %time%] 守护进程已在运行（锁文件存在），退出 > F:\literature-workflow-data\daemon-duplicate.log
    exit /b 1
)
echo %date% %time% > "%LOCK_FILE%"

if not exist F:\literature-workflow-data mkdir F:\literature-workflow-data
set PYTHONUTF8=1
.venv\Scripts\python.exe -u daemon.py >> F:\literature-workflow-data\daemon.log 2>&1

rem ---- 清理锁文件 ----
del "%LOCK_FILE%" 2>nul
