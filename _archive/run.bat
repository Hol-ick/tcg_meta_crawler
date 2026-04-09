@echo off
setlocal
chcp 65001 >nul 2>&1
cd /d "%~dp0"

echo ==================================================
echo   Marineford Collector -- Startup
echo ==================================================
echo.

REM --------------------------------------------------
REM STEP 1: Create virtual environment if missing
REM
REM 단순 파일 존재 체크만으로는 부족합니다.
REM 프로젝트 폴더명이 바뀌면 .venv 안의 pip.exe 런처가
REM 구 경로를 가리켜 "Fatal error in launcher" 오류가 납니다.
REM 파일 존재 여부 + 실제 실행 가능 여부를 함께 확인합니다.
REM --------------------------------------------------
echo [1/4] Checking virtual environment...
if not exist ".venv\Scripts\python.exe" goto :venv_create

REM venv 파일은 있지만 실제로 실행되는지 확인
".venv\Scripts\python.exe" --version >nul 2>&1
if errorlevel 1 goto :venv_stale
goto :venv_ok

:venv_stale
echo         Stale venv detected (folder may have been renamed).
echo         Recreating .venv ...
rmdir /s /q .venv

:venv_create
echo         Not found. Creating .venv ...
python -m venv .venv
if errorlevel 1 goto :err_venv
echo         Created.

:venv_ok
echo         OK
echo.

REM --------------------------------------------------
REM STEP 2: Install or sync Python dependencies
REM -q suppresses already-satisfied output noise
REM --------------------------------------------------
echo [2/4] Syncing dependencies...
".venv\Scripts\python.exe" -m pip install -r requirements.txt -q
if errorlevel 1 goto :err_pip
echo         OK
echo.

REM --------------------------------------------------
REM STEP 3: Install Playwright Chromium browser
REM Skipped automatically if already installed.
REM --------------------------------------------------
echo [3/4] Checking Playwright browser...
".venv\Scripts\python.exe" -m playwright install chromium
if errorlevel 1 goto :err_playwright
echo.

REM --------------------------------------------------
REM STEP 4: Determine run arguments
REM
REM With args : all args forwarded to main.py as-is.
REM   Example: run.bat --handle AnotherShop --since 260101
REM   Example: run.bat --no-headless --days 7
REM
REM No args   : interactive mode -- prompts for date range.
REM   "From" left blank  -> defaults to 260101 (2026-01-01)
REM   "To"   left blank  -> --until is omitted entirely;
REM                         main.py auto-fills today (UTC).
REM
REM Dates are validated by Python (date.fromisoformat).
REM An invalid format produces a clear error on launch.
REM --------------------------------------------------
if NOT "%~1"=="" goto :run_with_args

REM ---- Interactive mode ----------------------------------------
echo.
echo   [ 수집 기간 설정 ]
echo   형식: YYMMDD  (예: 260401 = 2026년 4월 1일)
echo   Enter 키를 누르면 [ ] 안의 기본값이 사용됩니다.
echo.

set "_SINCE="
set /p "_SINCE=  시작일 [260101 = 2026-01-01] : "
if "%_SINCE%"=="" set "_SINCE=260101"

set "_UNTIL="
set /p "_UNTIL=  종료일 [오늘              ] : "

echo.

REM Two separate goto paths -- avoids compound ( ) blocks entirely.
REM Parentheses inside a compound block confuse the CMD parser when
REM they appear inside quoted strings (e.g. date.today() in Python).
if "%_UNTIL%"=="" goto :args_no_until
echo   범위: %_SINCE% ~ %_UNTIL%  /  @Marineford_TCG
set "_ARGS=--handle Marineford_TCG --since %_SINCE% --until %_UNTIL% --max-tweets 3000"
goto :run_pipeline

:args_no_until
REM --until omitted: main.py defaults to today (UTC) automatically.
echo   범위: %_SINCE% ~ 오늘  /  @Marineford_TCG
set "_ARGS=--handle Marineford_TCG --since %_SINCE% --max-tweets 3000"
goto :run_pipeline

REM ---- Direct args pass-through --------------------------------
:run_with_args
set "_ARGS=%*"

REM ---- Run pipeline --------------------------------------------
:run_pipeline
echo [4/4] 크롤링 시작...
echo ==================================================
echo.
".venv\Scripts\python.exe" main.py %_ARGS%

REM Capture exit code NOW before any other command resets it.
set "_EXIT=%ERRORLEVEL%"

echo.
echo ==================================================
if %_EXIT% neq 0 goto :run_failed

echo   수집 완료.
echo.
echo   [ 다음 단계 ]
echo   1. output 폴더의 _preprocessed.xlsx 열기
echo      deck_name 열 확인 후 저장
echo   2. analyze.bat 실행하여 메타 분석 리포트 생성
goto :run_done

:run_failed
echo   오류 발생 (코드: %_EXIT%).
echo   트윗이 수집되지 않았다면 login.bat 으로 세션을 갱신하세요.

:run_done
echo ==================================================
echo.
pause
exit /b %_EXIT%

REM ==================================================
REM ERROR HANDLERS
REM All paths end with pause to keep the window open.
REM ==================================================

:err_venv
echo.
echo [ERROR] Failed to create virtual environment.
echo   Ensure Python 3.11 or later is installed and in PATH.
echo   Check with: python --version
echo.
pause
exit /b 1

:err_pip
echo.
echo [ERROR] pip install failed.
echo   Check your internet connection.
echo   Try: .venv\Scripts\python.exe -m pip install --upgrade pip
echo.
pause
exit /b 1

:err_playwright
echo.
echo [ERROR] Playwright browser install failed.
echo   Try manually: .venv\Scripts\playwright install chromium
echo.
pause
exit /b 1
