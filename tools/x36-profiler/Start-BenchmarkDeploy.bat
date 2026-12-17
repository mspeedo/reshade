@echo off
setlocal
cd /d "%~dp0"
set "HOST=%~1"
if not defined HOST if exist "..\BenchmarkHost12.exe" set "HOST=..\BenchmarkHost12.exe"
if not defined HOST if exist "..\..\BenchmarkHost12.exe" set "HOST=..\..\BenchmarkHost12.exe"
if not defined HOST set /p "HOST=Full path of BenchmarkHost12.exe: "
set "MAIL="
if not defined X36_BRIDGE_TOKEN if exist tkn.txt set "MAIL=--token-file tkn.txt"
if not defined X36_BRIDGE_TOKEN if not defined MAIL if exist token.txt set "MAIL=--token-file token.txt"
set "READ="
if exist actions-token.txt set "READ=--actions-token-file actions-token.txt"
echo Only use with your private mailbox. Allows installation of trusted benchmark builds.
echo Remote bridge updates enabled from mspeedo/reshade feat/bridge-deploy.
if not exist X36Launcher.exe (
    copy /b X36Bridge.exe X36Launcher.exe >nul
    if errorlevel 1 exit /b 1
)
X36Launcher.exe --supervise --repo mspeedo/x36-bridge-mailbox --benchmark "%HOST%" --deploy --minutes 60 %MAIL% %READ% --yes
if errorlevel 1 pause
