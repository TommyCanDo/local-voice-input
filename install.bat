@echo off
cd /d "%~dp0"
echo ============================================================
echo   Local Voice Input - One-Click Installer (Windows 10/11)
echo ============================================================
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install.ps1"
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo [ERROR] Installation failed. Please check the messages above.
    pause
    exit /b 1
)
echo.
pause
