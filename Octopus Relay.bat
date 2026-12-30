@echo off
rem Double-click this on Windows. Octopus Relay runs in WSL, the Linux inside Windows.
rem Nothing that wsl.exe says is hidden: it may ask for permission, or install something and take minutes.
title Octopus Relay - starting
echo Octopus Relay is starting. This window shows each step.
echo.
if not exist "%~dp0start.sh" goto unpacked
echo [1 of 4] %time:~0,8% Starting Linux (WSL)
echo          This takes some seconds, and the first time it can take minutes.
echo          If Windows asks for permission, it is setting up its Linux part.
wsl.exe -e true
rem wsl.exe reports its own errors as -1, which "if errorlevel 1" does not notice.
set code=%errorlevel%
if not "%code%"=="0" goto missing
echo          Done: Linux is running.
pushd "%~dp0"
wsl.exe -e sh ./start.sh 1
set code=%errorlevel%
popd
if "%code%"=="0" exit /b 0
rem start.sh has already said what is wrong, and waited.
if "%code%"=="1" exit /b 1
title Octopus Relay - stopped
echo.
echo PROBLEM: Linux (WSL) ended unexpectedly, with code %code%. If there is a message above, it says why.
echo Double-click this file to try again. If it happens again, restart the computer first.
goto wait
:unpacked
echo PROBLEM: The other files of Octopus Relay are not next to this one.
echo If you opened a ZIP file, right-click it, choose "Extract All", and start this file in the new folder.
goto wait
:missing
title Octopus Relay - Linux is missing
echo.
echo PROBLEM: Linux (WSL) did not start, code %code%. If there is a message above, it says why.
echo.
echo If Windows has just installed something, restart the computer and double-click this file again.
echo If Linux was never installed, you do that once:
echo.
echo   1. Right-click the Start button and open Terminal (Admin) or PowerShell (Admin).
echo   2. Type:  wsl --install -d Ubuntu
echo   3. Restart the computer, and choose a name and password when Ubuntu asks.
echo   4. Double-click this file again.
:wait
echo.
pause
exit /b 1
