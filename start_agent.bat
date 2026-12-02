@echo off
rem Double-click to start the AI DB Tuning Agent. Close the window or press Ctrl+C to stop.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start_windows.ps1" %*
pause
