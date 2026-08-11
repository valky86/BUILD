@echo off
setlocal

echo Stopping BUILD WebUI...
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -match 'webui\.py' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force; Write-Host ('Stopped PID ' + $_.ProcessId) }"

timeout /t 1 /nobreak >nul
powershell -NoProfile -Command "try { $r = (Invoke-WebRequest -Uri 'http://127.0.0.1:8189' -UseBasicParsing -TimeoutSec 2).StatusCode; Write-Host ('Still running: HTTP ' + $r) } catch { Write-Host 'WebUI stopped' }"
if not "%1"=="--no-pause" pause
