@echo off
REM OwnCam - phone camera -> OBS.  Works on home Wi-Fi, phone hotspot, or USB.
REM
REM   owncam                    ask for the IP (Enter = find the phone automatically)
REM   owncam 192.168.1.50       connect to the IP shown in the OwnCam app
REM   owncam usb                use the USB cable
REM   owncam 192.168.1.50 --dual  also open the second camera window
REM
REM Phone: open the OwnCam app - it shows the IP to type here.
REM OBS:   Add Source -> Video Capture Device -> "OBS Virtual Camera".
cd /d "%~dp0"
title OwnCam (console)
set "IP=%~1"
if not "%IP%"=="" shift
if "%IP%"=="" (
    echo.
    echo  Open the OwnCam app on your phone. It shows an IP address.
    echo  Type that IP and press Enter.
    echo  ^(Just press Enter to find the phone automatically, or type  usb  for the cable.^)
    echo.
    set /p "IP=  Phone IP: "
)
if "%IP%"=="" set "IP=auto"
if /i "%IP%"=="usb" (
    python "%~dp0owncam.py" %1 %2 %3 %4 %5 %6
) else (
    python "%~dp0owncam.py" --wifi %IP% %1 %2 %3 %4 %5 %6
)
echo.
echo Stream ended. Press any key to close.
pause >nul
