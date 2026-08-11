@echo off
setlocal
cd /d "%~dp0"

set "PY=python"
if exist "..\python_embeded\python.exe" set "PY=..\python_embeded\python.exe"

echo ============================================
echo  BUILD WebUI Launcher  (port 8189)
echo ============================================
echo.
echo [1/4] Stopping any running BUILD WebUI...
call STOP.CMD --no-pause

echo [2/4] Waiting for port 8189 to be free...
powershell -NoProfile -Command "for($i=0;$i -lt 20;$i++){ try { Invoke-WebRequest -Uri 'http://127.0.0.1:8189' -UseBasicParsing -TimeoutSec 1 | Out-Null } catch { exit 0 }; Start-Sleep -Milliseconds 500 }; exit 1"
if %errorlevel%==1 (
  echo     Port 8189 still occupied - aborting.
  pause
  exit /b 1
)
echo     Port free.

echo [3/4] Starting BUILD WebUI...
start "BUILD WebUI" "%PY%" webui.py --port 8189

echo [4/4] Waiting for WebUI to be ready...
powershell -NoProfile -Command "for($i=0;$i -lt 60;$i++){ try { $r = Invoke-WebRequest -Uri 'http://127.0.0.1:8189' -UseBasicParsing -TimeoutSec 2; if($r.StatusCode -eq 200){ exit 0 } } catch {}; Start-Sleep -Milliseconds 500 }; exit 1"
if %errorlevel%==0 (
  echo     WebUI is ready.
  echo Opening browser: http://127.0.0.1:8189
  start "" http://127.0.0.1:8189
) else (
  echo     WebUI did not respond within 30s - check the BUILD WebUI window for errors.
  pause
  exit /b 1
)

echo.
echo Done. Use STOP.CMD to stop the server.
pause
