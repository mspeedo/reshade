@echo off
setlocal
rem Manually launch a temporary X36 session. Edit the game image name as needed.
set "GAME=CrimsonDesert.exe"
set "MAILBOX=mspeedo/x36-bridge-mailbox"
set "MINUTES=20"

rem Preferred: set X36_BRIDGE_TOKEN in the parent environment.
rem Alternatively create a local token.txt containing ONLY the mailbox token.
rem Do not commit or share token.txt.
if defined X36_BRIDGE_TOKEN (
    "%~dp0X36Bridge.exe" --repo "%MAILBOX%" --game "%GAME%" --minutes %MINUTES% --wait-game 120 --yes
) else (
    if not exist "%~dp0token.txt" (
        echo Set X36_BRIDGE_TOKEN or create a private local token.txt first.
        exit /b 1
    )
    "%~dp0X36Bridge.exe" --repo "%MAILBOX%" --game "%GAME%" --minutes %MINUTES% --wait-game 120 --token-file "%~dp0token.txt" --yes
)
exit /b %errorlevel%
