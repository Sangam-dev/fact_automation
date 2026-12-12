@echo off
setlocal

set "ROOT=%~dp0"
set "PYTHON=%ROOT%myvenv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=%ROOT%.venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=%ROOT%venv\Scripts\python.exe"
if exist "%PYTHON%" goto :launch

set "PYTHON="
for /f "delims=" %%I in ('where python 2^>nul') do if not defined PYTHON set "PYTHON=%%I"
if not defined PYTHON (
    echo ERROR: Python was not found. Install Python or create myvenv first.
    pause
    exit /b 1
)

:launch
for %%I in ("%PYTHON%") do set "PYTHONW=%%~dpIpythonw.exe"
if not exist "%PYTHONW%" (
    echo ERROR: pythonw.exe was not found. Install Python with Tkinter support.
    pause
    exit /b 1
)
start "FACT Automation" /D "%ROOT%" "%PYTHONW%" -m api.dashboard
exit /b %errorlevel%
