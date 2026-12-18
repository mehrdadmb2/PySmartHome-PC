@echo off
setlocal
cd /d "%~dp0"
call "PySmartHome-Launcher.bat" %*
exit /b %errorlevel%
