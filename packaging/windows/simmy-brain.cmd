@echo off
setlocal
rem Run the bundled Simmy loopback brain (ws://127.0.0.1:8765/v1/session).
"%~dp0brain\python\python.exe" -I -B -m simmy.cli serve %*
exit /b %ERRORLEVEL%
