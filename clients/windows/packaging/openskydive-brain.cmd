@echo off
rem Start the bundled Simmy brain (built on OpenSkydive) on ws://127.0.0.1:8765 (loopback only).
rem Strictly Google Gemini Free Tier: primary real-time audiovisual & computer-use engine is
rem Gemini 3.8 Live (gemini-live:gemini-3.8-live, default), with gemini:gemini-3.5-flash-lite
rem retained strictly for visual pixel grounding when Windows UIA misses and as zero-cost fallback,
rem deterministic local safety checks, and zero local AI models.
rem Then open Simmy from the Start Menu, or run: openskydive-windows --text "..." [--private APP]
"%~dp0brain\python\python.exe" -I -B -m openskydive.cli serve --host 127.0.0.1 --provider gemini:gemini-3.5-flash-lite --decider local --stt gemini:gemini-3.5-flash-lite %*
