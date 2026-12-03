@echo off
rem PixyXend portable launcher
set PYTHONNOUSERSITE=1
set PYTHONPATH=
set PYTHONHOME=
start "" "%~dp0runtime\pythonw.exe" -E -s "%~dp0app\main.py" %*
