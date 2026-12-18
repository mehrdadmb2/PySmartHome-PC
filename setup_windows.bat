@echo off
setlocal
cd /d "%~dp0"
call "PySmartHome-Launcher.bat" --setup-only
exit /b %errorlevel%
