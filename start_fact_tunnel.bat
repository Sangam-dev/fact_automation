@echo off
setlocal

set "ROOT=%~dp0"
pushd "%ROOT%" || goto :fail

rem Prefer the project's virtual environment so API and worker share dependencies.
set "PYTHON=%ROOT%myvenv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=%ROOT%.venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=%ROOT%venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    where python >nul 2>&1
    if errorlevel 1 (
        echo ERROR: Python was not found. Install dependencies or create myvenv first.
        goto :fail
    )
    set "PYTHON=python"
)

set "NGROK="
where ngrok.exe >nul 2>&1
if not errorlevel 1 set "NGROK=ngrok.exe"
if not defined NGROK if exist "%ROOT%ngrok.exe" set "NGROK=%ROOT%ngrok.exe"
if not defined NGROK (
    echo ERROR: ngrok.exe was not found on PATH or in the project root.
    echo Install ngrok and add it to PATH, then run this file again.
    goto :fail
)

rem Check configuration without printing or exposing the API key.
"%PYTHON%" -c "from core.config import load_env; import os,sys; load_env(); sys.exit(0 if os.getenv('FACT_API_KEY','').strip() else 1)" >nul 2>&1
if errorlevel 1 (
    echo ERROR: FACT_API_KEY is missing from the project-root .env or environment.
    goto :fail
)

rem Do not launch a second API process on an already occupied local port.
"%PYTHON%" -c "import socket; s=socket.socket(); s.bind(('127.0.0.1',8000)); s.close()" >nul 2>&1
if errorlevel 1 (
    echo ERROR: Port 8000 is already in use. Stop the existing API before retrying.
    goto :fail
)

"%NGROK%" config check >nul 2>&1
if errorlevel 1 (
    echo ERROR: ngrok is not configured for this Windows user.
    echo Configure it once with: ngrok config add-authtoken YOUR_NGROK_AUTHTOKEN
    goto :fail
)

echo.
echo Optional: this changes the current Windows power plan on AC and battery.
echo WARNING: Never timeouts can drain the battery quickly and may shut down the PC.
choice /C YN /M "Set display and sleep timeout to Never on AC and battery"
if errorlevel 2 goto :power_settings_done
powercfg /change monitor-timeout-ac 0
if errorlevel 1 echo WARNING: Could not change the AC display timeout; set it in Windows Settings.
powercfg /change standby-timeout-ac 0
if errorlevel 1 echo WARNING: Could not change the AC sleep timeout; set it in Windows Settings.
powercfg /change monitor-timeout-dc 0
if errorlevel 1 echo WARNING: Could not change the battery display timeout; set it in Windows Settings.
powercfg /change standby-timeout-dc 0
if errorlevel 1 echo WARNING: Could not change the battery sleep timeout; set it in Windows Settings.
:power_settings_done

echo Starting the local API, desktop worker, and ngrok tunnel...
start "FACT Automation API" /D "%ROOT%" "%PYTHON%" -m uvicorn api.api:app --host 127.0.0.1 --port 8000
start "FACT Automation Worker" /D "%ROOT%" "%PYTHON%" -m api.workers

echo Waiting for the API and worker to be ready.
set /a ATTEMPTS=0
:wait_ready
"%PYTHON%" -c "import json,urllib.request; d=json.load(urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=2)); raise SystemExit(0 if d.get('desktop_worker_online') else 1)" >nul 2>&1
if not errorlevel 1 goto :start_tunnel
set /a ATTEMPTS+=1
if %ATTEMPTS% GEQ 60 (
    echo ERROR: API and worker did not become ready within 60 seconds.
    echo Check the API and worker windows before trying again.
    goto :fail
)
timeout /t 1 /nobreak >nul
goto :wait_ready

:start_tunnel
"%PYTHON%" -c "import json,urllib.request; d=json.load(urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=2)); print('WARNING: queue is paused; incoming jobs will wait.' if d.get('queue_paused') else 'Queue is active.')"
echo Starting ngrok. Use the HTTPS URL shown in the ngrok window.
start "FACT Automation ngrok" /D "%ROOT%" "%NGROK%" http 8000
echo.
echo All services were launched in separate windows.
echo Keep the API, worker, and ngrok windows running. The worker needs the
echo logged-in interactive FACT desktop session.
echo Press any key to close this launcher window.
pause >nul
popd
exit /b 0

:fail
echo.
echo Startup did not complete. Any API or worker windows already opened may
echo still be running; inspect them before trying again.
pause
popd
exit /b 1
