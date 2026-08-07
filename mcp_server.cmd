@echo off
rem 文献库 MCP 服务器启动器（Windows 版，供 Codex / Cherry Studio 等客户端使用）
rem 项目 .env 会被 mcp_server.py 自动加载，无需在此注入密钥
cd /d "%~dp0"
set PYTHONUTF8=1
".venv\Scripts\python.exe" "mcp_server.py"
