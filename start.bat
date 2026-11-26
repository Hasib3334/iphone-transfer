@echo off
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 transfer.py
) else (
    python transfer.py
)
pause
