@echo off
setlocal
cd /d "%~dp0"

echo ============================================
echo  Market Universe Finder - starting up
echo ============================================
echo.

REM .env is optional -- config.py carries the shipped settings. A laptop can
REM lose its .env on update (it stopped being tracked in the repo), so make
REM one from the template instead of refusing to start.
if not exist ".env" if exist ".env.example" copy /y ".env.example" ".env" >nul

REM The tool's packages (onnxruntime for the CAPTCHA solver) only exist for
REM 64-bit Python 3.10-3.14. A laptop whose own Python was newer (3.15) or
REM 32-bit failed with "No matching distribution found for onnxruntime".
REM So pick a supported Python ourselves, installing 3.12 if there is none.
call :find_python
if not defined PYEXE (
    echo [Setup] Installing Python 3.12 - the tool needs 64-bit Python 3.10 to 3.14.
    echo         This happens once and can take a minute...
    winget install --id Python.Python.3.12 -e --silent --accept-source-agreements --accept-package-agreements
    call :find_python
)
if not defined PYEXE (
    echo [ERROR] Could not find or install a supported Python.
    echo Install Python 3.12 ^(64-bit^) from https://www.python.org/downloads/ and run start.bat again.
    pause
    exit /b 1
)

REM An environment built earlier with an unsupported Python can never
REM install the packages -- rebuild it with the supported one.
set "VENV_OK="
if exist ".venv\Scripts\python.exe" for /f "delims=" %%R in ('call ".venv\Scripts\python.exe" -c "import sys,struct;v=sys.version_info;print('ok' if struct.calcsize('P')==8 and v[0]==3 and v[1] in range(10,15) else 'bad')" 2^>nul') do set "VENV_OK=%%R"
if exist ".venv\Scripts\python.exe" if not "%VENV_OK%"=="ok" (
    echo [Setup] Rebuilding the tool's Python environment with a supported Python version...
    rmdir /s /q ".venv"
)

where node >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Node.js is not installed or not on PATH.
    echo See REQUIREMENTS.md for install instructions.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [Setup] Creating Python virtual environment - this only happens once...
    "%PYEXE%" -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
)

echo [Setup] Checking Python packages are up to date...
".venv\Scripts\python.exe" -m pip install --quiet --upgrade pip
".venv\Scripts\python.exe" -m pip install --quiet -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Failed to install Python packages.
    pause
    exit /b 1
)

if not exist "web\node_modules" (
    echo [Setup] Installing web interface packages - this only happens once and may take a few minutes...
    pushd web
    call npm install
    popd
    if errorlevel 1 (
        echo [ERROR] Failed to install web packages.
        pause
        exit /b 1
    )
)

if not exist "web\.env.local" (
    echo NEXT_PUBLIC_API_BASE=http://localhost:8000> "web\.env.local"
)

echo.
echo [Start] Launching backend and web interface...
echo   Backend:  http://localhost:8000
echo   Web app:  http://localhost:3000
echo.
echo Two new windows will open - leave them running while you use the tool.
echo Close this window (or both new windows) to stop everything.
echo.

start "Market Universe Finder - backend" cmd /k ""%~dp0.venv\Scripts\python.exe" -m uvicorn api.main:app --host localhost --port 8000"
timeout /t 3 /nobreak >nul
start "Market Universe Finder - web" cmd /k "cd /d "%~dp0web" && npm run dev"

timeout /t 5 /nobreak >nul
start "" "http://localhost:3000"

echo Done. You can close this window now - the backend and web windows will keep running.
pause
exit /b 0

REM ---- Sets PYEXE to a 64-bit Python 3.10-3.14 (3.12 preferred), if any ----
:find_python
set "PYEXE="
for %%V in (3.12 3.13 3.11 3.14 3.10) do if not defined PYEXE call :try_python py -%%V
if not defined PYEXE call :try_python "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PYEXE call :try_python "%ProgramFiles%\Python312\python.exe"
if not defined PYEXE call :try_python python
exit /b 0

:try_python
for /f "delims=" %%P in ('call %* -c "import sys,struct;v=sys.version_info;print(sys.executable if struct.calcsize('P')==8 and v[0]==3 and v[1] in range(10,15) else '')" 2^>nul') do if not "%%P"=="" set "PYEXE=%%P"
exit /b 0
