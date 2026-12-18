@echo off
setlocal EnableExtensions
cd /d "%~dp0"

if not exist "logs" mkdir "logs" >nul 2>&1
set "LOG=%~dp0logs\launcher.log"
echo.>>"%LOG%"
echo [%date% %time%] PySmartHome-PC launcher started>>"%LOG%"

rem Setup-only mode must still verify dependencies even if an old server is alive.
if /i "%~1"=="--setup-only" goto :skip_health_check

rem If the service is already healthy, do not create a duplicate process.
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/api/health',timeout=1).read()" >nul 2>&1
  if not errorlevel 1 (
    echo [%date% %time%] Existing local server is healthy; no duplicate started.>>"%LOG%"
    echo PySmartHome-PC is already running at http://127.0.0.1:5000
    exit /b 0
  )
) else (
  py -3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/api/health',timeout=1).read()" >nul 2>&1
  if not errorlevel 1 (
    echo [%date% %time%] Existing local server is healthy; no duplicate started.>>"%LOG%"
    echo PySmartHome-PC is already running at http://127.0.0.1:5000
    exit /b 0
  )
)

:skip_health_check
echo [1/4] Checking Python 3.11+...
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "import sys; assert sys.version_info >= (3,11), 'Python 3.11 or newer is required'; print(sys.version)" >>"%LOG%" 2>&1
  if errorlevel 1 goto :python_error
) else (
  py -3 -c "import sys; assert sys.version_info >= (3,11), 'Python 3.11 or newer is required'; print(sys.version)" >>"%LOG%" 2>&1
  if errorlevel 1 goto :python_error
)

echo [2/4] Checking virtual environment...
if not exist ".venv\Scripts\python.exe" (
  py -3 -m venv .venv >>"%LOG%" 2>&1
  if errorlevel 1 goto :setup_error
)

".venv\Scripts\python.exe" -c "import sys; assert sys.version_info >= (3,11)" >nul 2>&1
if errorlevel 1 (
  echo The existing .venv uses an unsupported Python version.
  echo Delete or rename the .venv folder, then run this launcher again.
  echo [%date% %time%] Unsupported Python version in .venv.>>"%LOG%"
  exit /b 1
)

echo [3/4] Verifying dependencies...
".venv\Scripts\python.exe" -c "import flask,requests,waitress,dotenv" >nul 2>&1
set "DEPS_MISSING=%errorlevel%"
".venv\Scripts\python.exe" -c "import hashlib,pathlib; p=pathlib.Path('requirements.txt'); print(hashlib.sha256(p.read_bytes()).hexdigest(),end='')" >".venv\requirements.sha256.new"
if errorlevel 1 goto :setup_error
set "DEPS_CHANGED=0"
if not exist ".venv\requirements.sha256" set "DEPS_CHANGED=1"
if exist ".venv\requirements.sha256" (
  fc /b ".venv\requirements.sha256" ".venv\requirements.sha256.new" >nul 2>&1
  if errorlevel 1 set "DEPS_CHANGED=1"
)
if not "%DEPS_MISSING%"=="0" set "DEPS_CHANGED=1"

if "%DEPS_CHANGED%"=="1" (
  echo Installing or updating required packages. This can take a few minutes on first run...
  ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt >>"%LOG%" 2>&1
  if errorlevel 1 goto :dependency_error
  move /y ".venv\requirements.sha256.new" ".venv\requirements.sha256" >nul
) else (
  del ".venv\requirements.sha256.new" >nul 2>&1
  echo Dependencies are already current.
)

if /i "%~1"=="--setup-only" (
  echo Setup completed successfully. Run PySmartHome-Launcher.bat to start the server.
  echo [%date% %time%] Setup-only completed.>>"%LOG%"
  exit /b 0
)

echo [4/4] Starting PySmartHome-PC...
echo Dashboard: http://localhost:5000
echo LAN dashboard: http://YOUR-PC-IP:5000
echo Press CTRL+C to stop the server.
echo [%date% %time%] Starting server process.>>"%LOG%"
".venv\Scripts\python.exe" server.py
set "SERVER_EXIT=%errorlevel%"
echo [%date% %time%] Server process exited with code %SERVER_EXIT%.>>"%LOG%"
if not "%SERVER_EXIT%"=="0" (
  echo.
  echo The server stopped with an error. Check logs\launcher.log and the message above.
  pause
)
exit /b %SERVER_EXIT%

:python_error
echo Python 3.11 or newer was not found. Install Python and enable the Python Launcher.
echo [%date% %time%] Python check failed.>>"%LOG%"
pause
exit /b 1

:setup_error
echo Could not create or inspect the virtual environment. Check logs\launcher.log.
echo [%date% %time%] Virtual environment setup failed.>>"%LOG%"
pause
exit /b 1

:dependency_error
echo Dependency installation failed. Check your internet connection and logs\launcher.log.
echo [%date% %time%] Dependency installation failed.>>"%LOG%"
pause
exit /b 1
