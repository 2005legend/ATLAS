@echo off
REM Start freellmapi on VM 2 and open its dashboard. Needs Tailscale connected.
REM The SSH login also wakes VM 2 if InstaBox paused it.
set VM2=VM2_SSH_TARGET
set URL=http://VM2_TAILSCALE_IP:3001

echo Waking VM 2 and starting freellmapi...
ssh -o ConnectTimeout=120 -p 2222 %VM2% "cd /data/freellmapi/src && sudo docker compose up -d && sudo docker compose ps --format '{{.Name}}: {{.Status}}'"
if errorlevel 1 (
  echo Could not reach VM 2. Check Tailscale and try again.
  pause
  exit /b 1
)

echo Waiting for freellmapi to answer...
for /l %%i in (1,1,20) do (
  curl -s -o nul -w "%%{http_code}" %URL%/api/ping | findstr 200 >nul && goto up
  timeout /t 3 /nobreak >nul
)
echo freellmapi did not answer within 60 s. Check: ssh -p 2222 %VM2% "cd /data/freellmapi/src && sudo docker compose logs --tail 30"
pause
exit /b 1

:up
echo freellmapi is up: %URL%
start "" %URL%
