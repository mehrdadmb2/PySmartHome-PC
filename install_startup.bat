@echo off
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$w=New-Object -ComObject WScript.Shell; $s=$w.CreateShortcut((Join-Path ([Environment]::GetFolderPath('Startup')) 'PySmartHome-PC.lnk')); $s.TargetPath=(Join-Path (Get-Location) 'PySmartHome-Launcher.bat'); $s.WorkingDirectory=(Get-Location).Path; $s.Description='Start PySmartHome-PC with automatic dependency checks'; $s.Save()"
if errorlevel 1 (
  echo Could not create the Startup shortcut.
  pause
  exit /b 1
)
echo Startup shortcut installed. PySmartHome-PC will start after your next Windows sign-in.
pause
