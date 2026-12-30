@echo off
rem Double-click this on Windows. Octopus Relay runs in WSL, the Linux inside Windows.
rem Nothing that wsl.exe says is hidden: it may ask for permission, or install something and take minutes.
rem wsl.exe reports its own errors as -1, which "if errorlevel 1" does not notice.
echo Octopus Relay is starting. This window shows each step.
if not exist "%~dp0start.sh" goto unpacked
:start
title Octopus Relay - starting
echo.
echo [1 of 4] %time:~0,8% Starting Linux (WSL)
echo          This takes some seconds, and the first time it can take minutes.
echo          If Windows asks for permission, it is setting up its Linux part.
wsl.exe -e true
if not "%errorlevel%"=="0" goto missing
:run
title Octopus Relay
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
goto again

:missing
title Octopus Relay - Linux is missing
echo.
echo          Linux did not start. Looking for what is installed:
wsl.exe --list
if "%errorlevel%"=="0" goto broken
echo.
echo Octopus Relay needs Ubuntu, a free Linux that runs inside Windows. It is not installed yet.
echo If you installed it before and restarted: the first time only prepares Windows. The second time installs Ubuntu.
echo This window can install it now. That downloads some hundred megabytes and can take a while.
echo.
echo Free space on your drives:
powershell.exe -NoProfile -Command "Get-PSDrive -PSProvider FileSystem | Where-Object Free | ForEach-Object { '  {0}:  {1:N1} GB' -f $_.Name, ($_.Free / 1GB) }"
set free=
for /f %%g in ('powershell.exe -NoProfile -Command "[math]::Floor((Get-PSDrive $env:SystemDrive[0]).Free / 1GB)"') do set free=%%g
if not defined free goto choose
if %free% GEQ 5 goto choose
echo.
echo WARNING: Drive %SystemDrive% has less than 5 GB left. Windows puts a part of its Linux there in any case,
echo and stops with "Error: 112" or "not enough space on the disk" if there is no room.
echo Free some space first: open Settings, System, Storage. You can leave this window open meanwhile.
:choose
echo.
echo Press Enter to install Ubuntu on drive %SystemDrive%, or type the letter of another drive and press Enter.
echo To stop here, close this window.
set drive=
set /p "drive=Drive: "
set place=
if not defined drive goto install
set "drive=%drive:"=%"
if not defined drive goto choose
set "drive=%drive:~0,1%"
if /i "%drive%:"=="%SystemDrive%" goto install
if exist "%drive%:\" goto other
if not exist "%drive%:\*" goto nodrive
:other
set place=--location "%drive%:\WSL\Ubuntu"
:install
title Octopus Relay - installing Linux
echo.
echo          %time:~0,8% Installing Ubuntu. Answer Yes if Windows asks for permission.
echo.
echo          When Ubuntu asks for a name and a password, make up new ones. You see nothing while you type the password.
echo          When you then see a line that ends with $, type  exit  and press Enter. This window goes on by itself.
echo.
wsl.exe --install -d Ubuntu %place%
rem The code can also be the one of the last command typed in Ubuntu, so look whether Linux runs now.
set code=%errorlevel%
echo.
echo          %time:~0,8% Looking whether Linux runs now
wsl.exe -e true
if "%errorlevel%"=="0" goto run
title Octopus Relay - Linux is not ready
echo.
if not "%code%"=="0" goto failed
echo ALMOST DONE: Windows has to restart before it can go on.
echo Ubuntu itself comes after that: restart the computer, double-click this file again and press Enter to install it.
goto close
:failed
echo PROBLEM: The installation did not finish, code %code%. The message above says why.
echo   - "Error: 112" or "not enough space": free some space on drive %SystemDrive%.
echo   - A restart is needed or was asked for: restart the computer and double-click this file again.
echo   - "Virtualization is not enabled": it has to be turned on in the BIOS or UEFI of the computer.
goto again

:nodrive
echo There is no drive %drive%.
goto choose

:broken
echo.
echo PROBLEM: Linux is installed, but it did not start. The message above says why.
echo   - If Windows was just set up or updated, restart the computer and double-click this file again.
echo   - If it asks for the "Virtual Machine Platform": open Terminal (Admin) with a right-click on the Start button,
echo     type  wsl --install --no-distribution  and restart the computer.
:again
echo.
set answer=
set /p "answer=Press Enter to try again, or type X and press Enter to close this window: "
if /i "%answer%"=="x" exit /b 1
goto start

:unpacked
echo.
echo PROBLEM: The other files of Octopus Relay are not next to this one.
echo If you opened a ZIP file, right-click it, choose "Extract All", and start this file in the new folder.
:close
echo.
echo Press any key to close this window.
pause >nul
exit /b 1
