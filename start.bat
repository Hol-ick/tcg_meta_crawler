@echo off
chcp 65001 >nul 2>&1
cd /d "%~dp0"

title Marineford Collector - Meta Analyzer

:: ============================================================
::  Log file setup
:: ============================================================
set "LOGFILE=%~dp0error_log.txt"
echo ======================================== > "%LOGFILE%"
echo   Marineford Collector Startup Log                >> "%LOGFILE%"
echo   %DATE% %TIME%                         >> "%LOGFILE%"
echo   CWD: %CD%                             >> "%LOGFILE%"
echo ======================================== >> "%LOGFILE%"

:: Streamlit telemetry off
set STREAMLIT_BROWSER_GATHER_USAGE_STATS=false
set STREAMLIT_GATHER_USAGE_STATS=false
set STREAMLIT_SERVER_HEADLESS=false

echo.
echo ========================================
echo   Marineford Collector - Meta Analyzer
echo ========================================
echo.

:: ============================================================
::  Step 0: Streamlit first-run config (suppress email prompt)
:: ============================================================
set "STDIR=%USERPROFILE%\.streamlit"

if not exist "%STDIR%" mkdir "%STDIR%"

if not exist "%STDIR%\credentials.toml" (
    echo [0/4] Writing credentials.toml...
    echo [general]> "%STDIR%\credentials.toml"
    echo email = "">> "%STDIR%\credentials.toml"
)

if not exist "%STDIR%\config.toml" (
    echo [0/4] Writing config.toml...
    (
        echo [browser]
        echo gatherUsageStats = false
        echo.
        echo [server]
        echo headless = false
    ) > "%STDIR%\config.toml"
)

echo [0/4] Streamlit config OK.
echo [0/4] Streamlit config OK. >> "%LOGFILE%"
echo.

:: ============================================================
::  Step 1: Verify Python is installed
:: ============================================================
echo [1/4] Checking Python...
echo [1/4] Checking Python... >> "%LOGFILE%"

python --version >> "%LOGFILE%" 2>&1
if errorlevel 1 goto :err_no_python

echo [1/4] Python found.
echo [1/4] Python found. >> "%LOGFILE%"
echo.

:: ============================================================
::  Step 2: Virtual environment
:: ============================================================
echo [2/4] Checking virtual environment...
echo [2/4] Checking virtual environment... >> "%LOGFILE%"

if exist ".venv\Scripts\python.exe" goto :venv_activate

echo [2/4] Creating virtual environment (first run)...
echo [2/4] Creating venv... >> "%LOGFILE%"

python -m venv .venv >> "%LOGFILE%" 2>&1
if errorlevel 1 goto :err_venv

echo [2/4] Virtual environment created.
echo [2/4] venv created. >> "%LOGFILE%"

:venv_activate
echo [2/4] Activating virtual environment...
call ".venv\Scripts\activate.bat"

:: Check activation succeeded by verifying pip is now from .venv
".venv\Scripts\python.exe" --version >nul 2>&1
if errorlevel 1 goto :err_venv_activate

echo [2/4] Virtual environment active.
echo [2/4] venv active. >> "%LOGFILE%"
echo.

:: ============================================================
::  Step 3: Install packages
:: ============================================================
echo [3/4] Checking packages...
echo [3/4] Checking packages... >> "%LOGFILE%"

".venv\Scripts\python.exe" -m pip show streamlit >nul 2>&1
if not errorlevel 1 goto :packages_ok

echo [3/4] Installing requirements.txt...
echo [3/4] Running pip install... >> "%LOGFILE%"

".venv\Scripts\python.exe" -m pip install -r requirements.txt >> "%LOGFILE%" 2>&1
if errorlevel 1 goto :err_pip

echo [3/4] Installing Playwright Chromium browser...
echo [3/4] Running playwright install... >> "%LOGFILE%"

".venv\Scripts\python.exe" -m playwright install chromium >> "%LOGFILE%" 2>&1
if errorlevel 1 (
    echo [WARN] Playwright install may have failed - crawling may not work.
    echo [WARN] playwright install failed >> "%LOGFILE%"
)

:packages_ok
echo [3/4] Packages ready.
echo [3/4] Packages ready. >> "%LOGFILE%"
echo.

:: ============================================================
::  Step 4: Launch Streamlit
:: ============================================================
if not exist "data" mkdir data

echo [4/4] Launching Streamlit...
echo [4/4] Launching Streamlit... >> "%LOGFILE%"
echo.
echo ========================================
echo   Browser will open automatically.
echo   Press Ctrl+C to stop the server.
echo ========================================
echo.

".venv\Scripts\python.exe" -m streamlit run dashboard/app.py ^
    --server.port 8501 ^
    --server.headless false ^
    --browser.gatherUsageStats false

echo.
echo Server stopped.
echo %DATE% %TIME% - Server stopped >> "%LOGFILE%"
echo.
pause
exit /b 0

:: ============================================================
::  Error handlers
:: ============================================================
:err_no_python
echo.
echo [ERROR] Python not found!
echo [ERROR] Python not found! >> "%LOGFILE%"
echo         Install Python 3.11 or later from:
echo         https://www.python.org/downloads/
echo         Make sure to check "Add Python to PATH".
echo.
pause
exit /b 1

:err_venv
echo.
echo [ERROR] Failed to create virtual environment.
echo [ERROR] venv creation failed >> "%LOGFILE%"
echo         See error_log.txt for details.
echo.
pause
exit /b 1

:err_venv_activate
echo.
echo [ERROR] Virtual environment activation failed.
echo [ERROR] venv activation failed >> "%LOGFILE%"
echo         Try deleting the .venv folder and running again.
echo.
pause
exit /b 1

:err_pip
echo.
echo [ERROR] Package installation failed.
echo [ERROR] pip install failed >> "%LOGFILE%"
echo         See error_log.txt for details.
echo.
pause
exit /b 1
