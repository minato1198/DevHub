# Start (or update) the DevHub portal inside the devhub distro.
#
#   .\scripts\start-platform.ps1              # build and start
#   .\scripts\start-platform.ps1 -NoBuild     # start existing images
#
# The portal listens on PORTAL_PORT (default 8090) using host networking.
# Publishing to the LAN also needs .\scripts\devhub-network.ps1 as Administrator.

[CmdletBinding()]
param(
    [string]$Distro = "devhub",
    [switch]$NoBuild
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
# -e (exec) avoids the shell re-parse that strips backslashes from the Windows path.
$wslRoot = (& wsl -d $Distro -u dev -e wslpath -a $root).Trim().TrimEnd('/')
if (-not $wslRoot) { throw "Could not resolve the project path inside WSL." }

# stop-devhub.bat terminates the distro, so give dockerd time to come back.
$dockerReady = $false
for ($i = 0; $i -lt 60; $i++) {
    & wsl -d $Distro -u dev -e docker info *> $null
    if ($LASTEXITCODE -eq 0) { $dockerReady = $true; break }
    Start-Sleep -Seconds 1
}
if (-not $dockerReady) { throw "Docker daemon is not ready in the $Distro distro." }

$buildFlag = if ($NoBuild) { "" } else { "--build" }

$command = "cd '$wslRoot' && docker compose -f compose.platform.yaml up -d $buildFlag && docker compose -f compose.platform.yaml ps"
& wsl -d $Distro -u dev -- bash -lc $command
if ($LASTEXITCODE -ne 0) { throw "docker compose failed." }

Write-Host ""
Write-Host "Portal: http://localhost:8090 (inside this machine)"
Write-Host "LAN access: run .\scripts\devhub-network.ps1 from an elevated prompt."
