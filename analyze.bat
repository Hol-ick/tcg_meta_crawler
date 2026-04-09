@echo off
setlocal
chcp 65001 >nul 2>&1
cd /d "%~dp0"

echo ==================================================
echo   Marineford Collector -- Meta Analyzer
echo ==================================================
echo.

REM --------------------------------------------------
REM STEP 1: Verify virtual environment
REM
REM run.bat creates .venv on first launch.
REM If this is a fresh clone, run run.bat once first.
REM --------------------------------------------------
echo [1/3] Checking virtual environment...
if not exist ".venv\Scripts\python.exe" goto :venv_missing

REM 파일 존재 + 실제 실행 가능 여부 확인 (폴더명 변경 시 깨질 수 있음)
".venv\Scripts\python.exe" --version >nul 2>&1
if errorlevel 1 goto :venv_stale
goto :venv_ok

:venv_missing
echo         Not found.
echo         Run run.bat first to create .venv.
echo.
pause
exit /b 1

:venv_stale
echo         Stale venv detected (folder may have been renamed).
echo         Run run.bat to recreate .venv.
echo.
pause
exit /b 1

:venv_ok
echo         OK
echo.

REM --------------------------------------------------
REM STEP 2: Sync analysis dependencies (silent)
REM
REM pandas, openpyxl, matplotlib are in requirements.txt.
REM pip skips packages that are already up-to-date, so
REM this is a fast no-op on subsequent runs.
REM --------------------------------------------------
echo [2/3] Syncing dependencies...
".venv\Scripts\python.exe" -m pip install -r requirements.txt -q
if errorlevel 1 goto :err_pip
echo         OK
echo.

REM --------------------------------------------------
REM STEP 3: Determine analyzer arguments
REM
REM With CLI args : all args forwarded to analyzer.py.
REM   analyze.bat --game-type 유희왕
REM   analyze.bat --input output/results_20260309.csv
REM   analyze.bat --input output/ --top-n 20
REM   analyze.bat --input output/ --no-chart
REM
REM No args (double-click): defaults applied.
REM   --input  output/    -- scans all results_*.csv
REM   --out-dir analysis/ -- Excel + PNG written here
REM --------------------------------------------------
if NOT "%~1"=="" goto :run_with_args

REM ---- Default (no args / double-click) mode -------
set "_ARGS=--input output/ --out-dir analysis/"
goto :run_analyzer

REM ---- CLI args pass-through -----------------------
:run_with_args
set "_ARGS=%*"

REM ---- Execute -------------------------------------
:run_analyzer
echo [3/3] Running analyzer...
echo ==================================================
echo.
".venv\Scripts\python.exe" analyzer.py %_ARGS%

REM Capture ERRORLEVEL NOW -- the very next line after Python exits.
REM Any command between python.exe and this line would overwrite it.
set "_EXIT=%ERRORLEVEL%"

echo.
echo ==================================================
if %_EXIT% equ 0 goto :success
echo   Finished with error code: %_EXIT%
echo   Check the output above for details.
goto :done

:success
echo   Analysis complete.
echo   Reports saved in: analysis\

:done
echo ==================================================
echo.
pause
exit /b %_EXIT%

REM ==================================================
REM ERROR HANDLERS
REM All paths end with pause to keep the window open.
REM ==================================================

:err_pip
echo.
echo [ERROR] pip install failed.
echo   Check your internet connection or proxy settings.
echo   Manual fix: .venv\Scripts\python.exe -m pip install -r requirements.txt
echo.
pause
exit /b 1
