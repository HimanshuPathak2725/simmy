@echo off
rem Manage the checked local speech models used by the bundled brain.
"%~dp0..\brain\python\python.exe" -B -m openskydive.cli speech-model %*
