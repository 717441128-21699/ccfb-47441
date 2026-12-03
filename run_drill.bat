@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === Metro Night Dispatch - overnight drill (48 orders) ===
py -3.12 scripts\drill.py %*
echo.
echo Drill finished, exit code %ERRORLEVEL%
pause
