# Send the current branch to VM 2's private copy of the repository, so coding jobs start from your latest code.
# Nothing goes to GitHub. Usage:  .\laptop\sync-vm2-repo.ps1
if (-not $vm2) { $vm2 = @('-p', '2222', 'VM2_SSH_TARGET') }     # a private wrapper may set $vm2 first
$repo = Split-Path $PSScriptRoot
$branch = (git -C $repo branch --show-current).Trim()
if (-not $branch) { Write-Host 'Check out a branch first.' -ForegroundColor Yellow; exit 1 }
if (git -C $repo status --porcelain) { Write-Host 'Note: uncommitted changes are not sent.' -ForegroundColor Yellow }
$file = Join-Path $env:TEMP 'atlas-sync.bundle'
git -C $repo bundle create $file $branch 2>$null
& scp -q -P 2222 -o BatchMode=yes $file "$($vm2[-1]):/tmp/atlas-sync.bundle"
& ssh -o BatchMode=yes @vm2 "sudo git --git-dir=/srv/atlas/repos/atlas.git fetch -q /tmp/atlas-sync.bundle +refs/heads/${branch}:refs/heads/${branch} && sudo chmod -R a+rX /srv/atlas/repos/atlas.git && sudo git --git-dir=/srv/atlas/repos/atlas.git log -1 --format=%h%x20%s $branch; rm -f /tmp/atlas-sync.bundle"
Remove-Item $file
