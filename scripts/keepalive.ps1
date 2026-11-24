# Keep the devhub WSL instance (and the DevHub portal) running.
#
# WSL terminates its VM when no Windows-side handle to the distro is open.
# That stops the portal and every workspace; workspaces then auto-start again
# via their restart policy, bypassing the portal's concurrent-start cap.
# This script holds one handle open and makes sure the portal is up.
#
#   .\scripts\keepalive.ps1                  # start portal, then hold forever
#   .\scripts\keepalive.ps1 -NoPortal        # hold only
#   .\scripts\install-keepalive-task.ps1     # run this at every logon

[CmdletBinding()]
param(
    [string]$Distro = "devhub",
    [switch]$NoPortal
)

$ErrorActionPreference = "Stop"

if (-not $NoPortal) {
    try {
        & (Join-Path $PSScriptRoot "start-platform.ps1") -Distro $Distro -NoBuild
    } catch {
        Write-Warning "portal start failed: $_"
    }
}

# Each round holds the distro for one hour; a dead distro is re-opened here.
while ($true) {
    & wsl -d $Distro -u dev -e sleep 3600
    if ($LASTEXITCODE -ne 0) { Start-Sleep -Seconds 10 }
}
