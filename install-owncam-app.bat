@echo off
REM (Re)build and install the OwnCam camera app onto the phone.
REM Only needed once, or after editing the app source, or for a new phone.
REM On first install the phone shows a Camera permission prompt - tap "While using the app".
cd /d "%~dp0"
title Build + install OwnCam
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build_apk.ps1"
if errorlevel 1 goto :err
set "ADB=%~dp0platform-tools\adb.exe"
if not exist "%ADB%" set "ADB=adb"
"%ADB%" install -r "%~dp0OwnCam.apk"
if errorlevel 1 goto :err
echo.
echo Done. Now run owncam.bat
pause >nul
goto :eof
:err
echo Build or install failed. See messages above.
pause >nul
