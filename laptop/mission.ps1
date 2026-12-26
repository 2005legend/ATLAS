# Open Mission Control in the browser.
#   .\mission.ps1            the real team on VM 1, through an SSH tunnel (nothing new is exposed on the network)
#   .\mission.ps1 -Local     everything on this laptop: sample tasks, your free model gateway, no Telegram, no VM changes
#   .\mission.ps1 -Phone     the real team, also on your own phone through Tailscale (never the public internet)
# Ctrl+C stops what this script started.
param([switch]$Local, [switch]$NoBrowser, [switch]$Phone)
$ErrorActionPreference = 'Stop'

# --- edit for your VM (same values as wake-vms.ps1) ---
if (-not $vm1) { $vm1 = @('-p', '2222', 'VM1_SSH_TARGET') }     # a private wrapper may set $vm1 first
$gateway = $(if ($env:ATLAS_LLM_URL) { $env:ATLAS_LLM_URL } else { 'http://VM2_TAILSCALE_IP:3001/v1' })   # -Local only
$gatewayKey = "$env:USERPROFILE\sidaarth\freellm-local\secrets\unified_key.txt"       # -Local only

$here = $PSScriptRoot
$repo = Split-Path $here
$started = @()
function Test-Port($p) { [bool](Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue) }
function Wait-Port($p, $what) { foreach ($i in 1..90) { if (Test-Port $p) { return }; Start-Sleep -Milliseconds 500 }; throw "$what did not start on port $p" }

try {
    foreach ($p in 8110, 8766) { if (Test-Port $p) { throw "Port $p is already in use. Close the other Mission Control window first." } }
    if ($Local) {
        $root = Join-Path $env:LOCALAPPDATA 'atlas-mission'
        New-Item -ItemType Directory -Force $root | Out-Null
        foreach ($n in 'token', 'sample-pa-token') {
            $f = Join-Path $root $n
            if (-not (Test-Path $f)) { [IO.File]::WriteAllText($f, [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')) }
        }
        $env:ENG_ROOT = $root; $env:MISSION_ENABLED = '1'; $env:MISSION_OWNER = $env:USERNAME
        $env:MISSION_LLM_URL = $gateway; $env:MISSION_LLM_KEY_FILE = $gatewayKey
        $env:MISSION_PA_URL = 'http://127.0.0.1:8199'; $env:MISSION_PA_TOKEN_FILE = "$root\sample-pa-token"; $env:MISSION_NOTIFY = 'off'
        $env:PA_URL = 'http://127.0.0.1:8199'; $env:PA_TOKEN_FILE = "$root\sample-pa-token"; $env:ENG_TOKEN_FILE = "$root\token"
        $started += Start-Process python -ArgumentList "`"$repo\tests\m3\fake_pa.py`" 8199" -NoNewWindow -PassThru
        $started += Start-Process python -ArgumentList '-m uvicorn app:app --host 127.0.0.1 --port 8110 --log-level warning' -WorkingDirectory "$repo\assistant\eng_service" -NoNewWindow -PassThru
        Write-Host "Local team: data in $root, sample tasks only."
    } else {
        if (-not (Test-Path "$env:USERPROFILE\.hermes-dashboard\eng-token")) { throw "Token missing: $env:USERPROFILE\.hermes-dashboard\eng-token (see docs/11-mission-control.md)" }
        Write-Host 'Waking VM 1 and opening the tunnel...'
        $tunnelArgs = @('-N', '-L', '127.0.0.1:8110:127.0.0.1:8110', '-o', 'BatchMode=yes', '-o', 'ExitOnForwardFailure=yes', '-o', 'ServerAliveInterval=30', '-o', 'ConnectTimeout=60') + $vm1
        $tunnel = Start-Process ssh -ArgumentList $tunnelArgs -NoNewWindow -PassThru
        $started += $tunnel
    }
    Wait-Port 8110 'The team service'
    $env:DASHBOARD_PORT = '8766'
    $flags = @('--mission'); if ($NoBrowser) { $flags += '--no-browser' }
    if ($Phone -and -not $Local) {
        $ts = (Get-Command tailscale -ErrorAction SilentlyContinue).Source
        if (-not $ts) { $ts = "$env:ProgramFiles\Tailscale\tailscale.exe" }
        $env:DASHBOARD_PHONE = '1'; $env:TAILSCALE_EXE = $ts
        $server = Start-Process python -ArgumentList (@("`"$here\dashboard\server.py`"") + $flags) -NoNewWindow -PassThru
        $started += $server
        Wait-Port 8766 'The dashboard'
        $serve = Start-Process $ts -ArgumentList 'serve --http=8766 http://127.0.0.1:8766' -NoNewWindow -PassThru
        $started += $serve
        $name = (& $ts status --json | ConvertFrom-Json).Self.DNSName.TrimEnd('.')
        Write-Host "On your phone (Tailscale on): http://$($name.Split('.')[0]):8766/mission"      # the short name: Chrome turns full names into https, which fails here
        while (-not $server.HasExited -and -not $serve.HasExited) {      # the tunnel drops when VM 1 pauses or the laptop sleeps
            Start-Sleep -Seconds 5
            if ($tunnel.HasExited) { $tunnel = Start-Process ssh -ArgumentList $tunnelArgs -NoNewWindow -PassThru; $started += $tunnel; Start-Sleep -Seconds 10 }
        }
        if ($serve.HasExited) { throw 'Tailscale stopped sharing the dashboard. Is Tailscale on?' }
    } else { python "$here\dashboard\server.py" @flags }
} finally {
    foreach ($p in $started) { if (-not $p.HasExited) { Stop-Process -Id $p.Id -Confirm:$false } }
}
