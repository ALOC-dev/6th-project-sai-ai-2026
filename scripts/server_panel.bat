@echo off
rem SAI AI server panel (double-click to run)
cd /d "%~dp0.."
start "" ".venv\Scripts\pythonw.exe" -m scripts.server_panel
