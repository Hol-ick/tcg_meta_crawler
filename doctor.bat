@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1
cd /d "%~dp0"

echo.
echo ==================================================
echo   Marineford Collector -- 환경 진단 (doctor.bat)
echo ==================================================
echo.
echo   문제가 발생했을 때 실행하세요.
echo   진단 결과를 담당자에게 캡처해서 전달해 주세요.
echo.
echo ==================================================
echo.

set "_PASS=0"
set "_FAIL=0"
set "_WARN=0"

REM ==================================================
REM [1/4] Python PATH 등록 여부
REM ==================================================
echo [1/4] Python 실행 가능 여부...

where python >nul 2>&1
if errorlevel 1 goto :no_python

echo   [OK] python 명령어 인식됨
set /a "_PASS+=1"
goto :check_version

:no_python
echo   [FAIL] Python을 찾을 수 없습니다.
echo.
echo   조치 방법:
echo   1. https://www.python.org/downloads/ 에서 Python 3.11 이상 설치
echo   2. 설치 시 "Add Python to PATH" 반드시 체크
echo   3. 설치 완료 후 이 파일 다시 실행
echo.
set /a "_FAIL+=1"
goto :summary

REM ==================================================
REM [2/4] Python 버전 확인 (3.11 이상 필요)
REM ==================================================
:check_version
echo [2/4] Python 버전 확인...

for /f "tokens=2" %%V in ('python --version 2^>^&1') do set "_PY_VER=%%V"

if "%_PY_VER%"=="" goto :bad_version

REM major 버전 추출
for /f "tokens=1 delims=." %%A in ("%_PY_VER%") do set "_PY_MAJOR=%%A"

REM minor 버전 추출
for /f "tokens=2 delims=." %%B in ("%_PY_VER%") do set "_PY_MINOR=%%B"

if "%_PY_MAJOR%"=="" goto :bad_version
if "%_PY_MINOR%"=="" goto :bad_version

if %_PY_MAJOR% LSS 3 goto :bad_version
if %_PY_MAJOR% GTR 3 goto :version_ok

REM major == 3 인 경우만 minor 체크
if %_PY_MINOR% LSS 11 goto :bad_version

:version_ok
echo   [OK] Python %_PY_VER% (3.11 이상 확인)
set /a "_PASS+=1"
goto :check_path

:bad_version
echo   [FAIL] Python 버전이 너무 낮습니다 (현재: %_PY_VER%)
echo.
echo   조치 방법:
echo   1. https://www.python.org/downloads/ 에서 Python 3.11 이상 설치
echo   2. 기존 Python은 제거 후 신규 설치 권장
echo.
set /a "_FAIL+=1"
goto :check_path

REM ==================================================
REM [3/4] 프로젝트 경로 안전성 확인
REM
REM 경로에 한글 또는 공백이 있으면 .venv 내부 pip 런처가
REM "Fatal error in launcher" 오류를 낼 수 있습니다.
REM 실제 venv 생성 시도로 확인하는 것이 가장 확실합니다.
REM ==================================================
:check_path
echo [3/4] 프로젝트 경로 안전성 확인...

set "_PROJ_PATH=%~dp0"
echo   경로: %_PROJ_PATH%

REM -- 공백 감지 --
echo %_PROJ_PATH% | findstr " " >nul 2>&1
if not errorlevel 1 goto :path_has_space

REM -- 비 ASCII 문자 감지 (한글 등) --
REM findstr /r 으로 알파벳/숫자/구분자 외 문자가 있으면 경고
echo %_PROJ_PATH% | findstr /r /v "^[a-zA-Z0-9\\:_\-\.]*$" >nul 2>&1
if not errorlevel 1 goto :path_has_nonascii

echo   [OK] 경로에 공백 및 비ASCII 문자 없음
set /a "_PASS+=1"
goto :check_venv

:path_has_space
echo   [WARN] 경로에 공백이 포함되어 있습니다.
echo   권장 조치: 공백 없는 경로로 프로젝트 폴더를 이동하세요.
echo   예) C:\Marineford_Collector\
set /a "_WARN+=1"
goto :check_venv

:path_has_nonascii
echo   [WARN] 경로에 한글 등 특수 문자가 포함되어 있습니다.
echo   권장 조치: 영문/숫자만 있는 경로로 폴더를 이동하세요.
echo   예) C:\Marineford_Collector\
set /a "_WARN+=1"
goto :check_venv

REM ==================================================
REM [4/4] .venv 가상환경 실제 동작 확인
REM ==================================================
:check_venv
echo [4/4] 가상환경 상태 확인...

if not exist ".venv\Scripts\python.exe" goto :no_venv

".venv\Scripts\python.exe" --version >nul 2>&1
if errorlevel 1 goto :stale_venv

echo   [OK] .venv 정상 작동 중
set /a "_PASS+=1"
goto :summary

:no_venv
echo   [INFO] .venv 가상환경 없음 (첫 실행 시 자동 생성됨)
echo   Marineford_Collector.exe 를 실행하면 자동으로 구성됩니다.
set /a "_WARN+=1"
goto :summary

:stale_venv
echo   [WARN] .venv 가 손상되어 있습니다 (폴더 이동 시 발생).
echo   조치: .venv 폴더를 삭제 후 Marineford_Collector.exe 재실행
set /a "_WARN+=1"
goto :summary

REM ==================================================
REM 최종 요약
REM ==================================================
:summary
echo.
echo ==================================================
echo   진단 결과 요약
echo   [OK] %_PASS%개  /  [WARN] %_WARN%개  /  [FAIL] %_FAIL%개
echo ==================================================

if %_FAIL% GTR 0 goto :result_fail
if %_WARN% GTR 0 goto :result_warn
goto :result_ok

:result_fail
echo.
echo   [!] 실행 불가 문제가 있습니다.
echo   위의 [FAIL] 항목을 조치한 후 다시 시도하세요.
echo.
echo   해결이 안 되면 이 화면을 캡처해서 담당자에게 보내주세요.
echo.
pause
exit /b 1

:result_warn
echo.
echo   [!] 경고 항목이 있습니다.
echo   지금 당장 실행은 가능하나, 오류 발생 시 위 항목을 확인하세요.
echo.
pause
exit /b 0

:result_ok
echo.
echo   모든 항목 정상입니다.
echo   Marineford_Collector.exe 를 실행하세요.
echo.
pause
exit /b 0
