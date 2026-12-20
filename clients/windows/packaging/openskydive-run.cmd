@echo off
rem Run the bundled brain directly, including its local speech-to-text options.
"%~dp0..\brain\python\python.exe" -B -m openskydive.cli run %*
