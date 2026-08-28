@echo off
chcp 65001 >nul
rem 开机自动备份 literature-workflow 输出到 G盘(T3)
cd /d C:\Users\admin\literature-workflow
.venv\Scripts\python.exe auto_backup.py >> F:\literature-workflow-data\backup.log 2>&1
