@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === FastAPI smoke test (31 checks) ===
py -3.12 scripts\smoke_api.py %*
pause
