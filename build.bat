@echo off
setlocal
chcp 65001 >nul 2>&1
cd /d "%~dp0"

echo ==================================================
echo   Marineford_Collector -- Build .exe
echo ==================================================
echo.

REM Ensure venv exists
if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv not found. Run run.bat first to create the environment.
    pause
    exit /b 1
)

REM Install PyInstaller if missing
".venv\Scripts\python.exe" -m pip show pyinstaller >nul 2>&1
if errorlevel 1 (
    echo [1/2] PyInstaller 설치 중...
    ".venv\Scripts\python.exe" -m pip install pyinstaller -q
    if errorlevel 1 (
        echo [ERROR] PyInstaller 설치 실패.
        pause
        exit /b 1
    )
    echo       OK
) else (
    echo [1/2] PyInstaller 확인 완료.
)

echo [2/2] Marineford_Collector.exe 빌드 중...
".venv\Scripts\python.exe" -m PyInstaller ^
    --onefile ^
    --noconsole ^
    --name Marineford_Collector ^
    --clean ^
    launcher.py

if errorlevel 1 (
    echo.
    echo [ERROR] 빌드 실패.
    pause
    exit /b 1
)

echo.
echo ==================================================
echo   빌드 완료!
echo   dist\Marineford_Collector.exe 를 프로젝트 폴더에 복사하여 사용하세요.
echo.
echo   배포 시 포함할 파일/폴더:
echo     Marineford_Collector.exe
echo     main.py
echo     requirements.txt
echo     config\
echo     src\
echo ==================================================
echo.
pause
