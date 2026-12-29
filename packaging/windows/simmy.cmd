@echo off
setlocal
rem Launch Simmy (100% PSF-signed pythonw.exe -I -B -m simmy.win_host)
rem when called with no arguments or desktop host flags, or invoke the bundled
rem Simmy CLI (Gemini-only) for CLI subcommands.
if "%~1"=="" goto :launch_host
if /I "%~1"=="--minimized" goto :launch_host
if /I "%~1"=="--onboarding" goto :launch_host
if /I "%~1"=="--open-panel" goto :launch_host
if /I "%~1"=="--port" goto :launch_host
if /I "%~1"=="--server" goto :launch_host
if /I "%~1"=="--edge-fallback" goto :launch_host

"%~dp0..\brain\python\python.exe" -I -B -m simmy.cli %*
exit /b %ERRORLEVEL%

:launch_host
start "" "%~dp0..\brain\python\pythonw.exe" -I -B -m simmy.win_host %*
exit /b %ERRORLEVEL%
