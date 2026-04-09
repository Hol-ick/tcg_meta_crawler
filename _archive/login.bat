@echo off
setlocal
chcp 65001 >nul 2>&1
cd /d "%~dp0"

echo ==================================================
echo   Marineford Collector -- X 로그인
echo ==================================================
echo.
echo   크롤링 전 최초 1회 실행 필요합니다.
echo   브라우저가 열리면 X(트위터)에 로그인하고
echo   완료 후 이 창으로 돌아와 Enter 를 누르세요.
echo.
echo ==================================================
echo.

REM --------------------------------------------------
REM STEP 1: 가상환경 확인
REM run.bat 을 먼저 실행해 .venv 를 생성해 두어야 합니다.
REM --------------------------------------------------
if not exist ".venv\Scripts\python.exe" goto :venv_missing

REM 파일 존재 + 실제 실행 가능 여부 확인 (폴더명 변경 시 깨질 수 있음)
".venv\Scripts\python.exe" --version >nul 2>&1
if errorlevel 1 goto :venv_stale
goto :venv_ok

:venv_missing
echo [ERROR] 가상환경이 없습니다.
echo         run.bat 을 먼저 한 번 실행해 .venv 를 생성해 주세요.
echo.
pause
exit /b 1

:venv_stale
echo [ERROR] 가상환경이 깨져 있습니다 (폴더명 변경 등).
echo         run.bat 을 실행하면 자동으로 재생성됩니다.
echo.
pause
exit /b 1

:venv_ok
echo [1/2] 가상환경 확인 OK
echo.

REM --------------------------------------------------
REM STEP 2: 로그인 모드로 main.py 실행
REM --login 플래그는 브라우저를 열고 세션을 저장하며
REM 크롤링은 수행하지 않습니다.
REM --------------------------------------------------
echo [2/2] 브라우저를 시작합니다...
echo.

".venv\Scripts\python.exe" main.py --login

set "_EXIT=%ERRORLEVEL%"

echo.
echo ==================================================
if %_EXIT% equ 0 (
    echo   로그인 완료. 이제 run.bat 으로 크롤링할 수 있습니다.
) else (
    echo   로그인에 실패했습니다 ^(코드: %_EXIT%^).
    echo   브라우저 창에서 로그인을 완전히 마친 뒤
    echo   Enter 를 눌렀는지 확인하고 다시 시도하세요.
)
echo ==================================================
echo.
pause
exit /b %_EXIT%
