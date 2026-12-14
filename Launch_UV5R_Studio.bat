@echo off
title UV-5R Mini Theme & Flash Studio
cd /d "%~dp0"

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo Python 3 was not found on your system.
    echo Please install Python 3 from https://python.org
    echo Make sure to check "Add Python to PATH" during installation!
    pause
    exit /b 1
)

python -c "import serial" >nul 2>nul
if %errorlevel% neq 0 (
    echo Installing required pyserial library...
    python -m pip install pyserial pillow
)

start "" pythonw uv5r_standalone.py
exit /b 0
