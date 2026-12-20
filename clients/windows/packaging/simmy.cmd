@echo off
setlocal
rem Launch the Simmy desktop app when called with no arguments,
rem or invoke the bundled Simmy CLI (built on OpenSkydive, Gemini-only).
if "%~1"=="" (
  start "" "%~dp0simmy-desktop.exe"
  exit /b %ERRORLEVEL%
)
"%~dp0..\brain\python\python.exe" -I -B -m openskydive.cli %*
exit /b %ERRORLEVEL%
