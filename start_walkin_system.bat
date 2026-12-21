@echo off
cd /d "%~dp0"
echo ===================================================
echo   PMS Walk-in Auto Pass System (Phase 1)
echo ===================================================

set "PY_CMD="
if exist "C:\Users\ASUS\AppData\Local\Programs\Python\Python311\python.exe" (
    set "PY_CMD=C:\Users\ASUS\AppData\Local\Programs\Python\Python311\python.exe"
) else (
    where py >nul 2>&1
    if %errorlevel%==0 (
        set "PY_CMD=py -3"
    ) else (
        where python >nul 2>&1
        if %errorlevel%==0 (
            set "PY_CMD=python"
        )
    )
)

if "%PY_CMD%"=="" (
    echo [ERROR] Python 3 is not installed on this PC!
    echo Please install Python 3.11+ from https://www.python.org/downloads/
    pause
    exit /b 1
)

echo Using Python: %PY_CMD%
%PY_CMD% -c "import cv2, zk, requests, numpy" >nul 2>&1
if %errorlevel% neq 0 (
    echo Installing required packages: opencv-python pyzk requests numpy ...
    %PY_CMD% -m pip install opencv-python pyzk requests numpy
    if %errorlevel% neq 0 (
        echo [ERROR] Package installation failed.
        pause
        exit /b 1
    )
)

echo Starting server on http://localhost:8095 ...
start "PMS Walk-in Auto Pass Server" cmd /k "cd /d ""%~dp0"" && %PY_CMD% app.py"
timeout /t 3 /nobreak >nul
start "" http://localhost:8095
