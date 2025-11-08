@echo off
REM -----------------------------------------------------
REM Karma Progress HUD launcher
REM Adjust PYTHON and SCRIPT path if needed
REM -----------------------------------------------------

set PYTHON="C:\Users\%USERNAME%\AppData\Local\Programs\Python\Python313\python.exe"
set SCRIPT="D:\karma_progress\karma_progress_combined.py"

echo Launching Karma Progress HUD...
%PYTHON% %SCRIPT%

pause
