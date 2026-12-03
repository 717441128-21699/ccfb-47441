@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === Starting FastAPI: http://127.0.0.1:8099  (interactive docs: /docs) ===
py -3.12 -m uvicorn app.main:app --host 127.0.0.1 --port 8099
pause
