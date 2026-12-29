@echo off
rem Double-click this on Windows. Octopus Relay runs in WSL, the Linux inside Windows.
title Octopus Relay
wsl.exe -e true >nul 2>nul
if errorlevel 1 goto missing
pushd "%~dp0"
wsl.exe -e sh ./start.sh
popd
exit /b
:missing
echo Octopus Relay needs WSL, the Linux inside Windows. You install it once:
echo.
echo   1. Right-click the Start button and open Terminal (Admin) or PowerShell (Admin).
echo   2. Type:  wsl --install -d Ubuntu
echo   3. Restart the computer, and choose a name and password when Ubuntu asks.
echo   4. Double-click this file again.
echo.
pause
