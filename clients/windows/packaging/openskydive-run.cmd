@echo off
rem Run the bundled Simmy CLI (built on OpenSkydive) in Gemini-only mode (dry-run by default).
"%~dp0..\brain\python\python.exe" -I -B -m openskydive.cli run --provider gemini:gemini-3.5-flash-lite --decider local --stt gemini:gemini-3.5-flash-lite %*
