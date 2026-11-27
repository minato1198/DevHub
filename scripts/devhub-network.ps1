# Publish the DevHub portal and workspace ports on the Windows LAN.
#
# Supported modes (auto-detected from the distro):
#   mirrored - WSL shares the Windows network interfaces. No portproxy is needed;
#              only firewall rules. Survives WSL restarts and IP changes.
#   nat      - WSL has its own IP. Adds netsh portproxy entries 8090 and
#              30000-30149. Must be re-run after every WSL restart because the
#              WSL IP changes.
#
# Usage:
#   .\scripts\devhub-network.ps1            # publish (elevated)
#   .\scripts\devhub-network.ps1 -Check             # report status only (no elevation)
#   .\scripts\devhub-network.ps1 -PortalOnly        # open only the portal port
#   .\scripts\devhub-network.ps1 -Remove            # remove rules and portproxy entries
#
# The WSL firewall setting is read from %USERPROFILE%\.wslconfig:
#   [wsl2]
#   networkingMode=mirrored
#   firewall=false     # keep only if you cannot create Hyper-V firewall rules

[CmdletBinding()]
param(
    [string]$Distro = "devhub",
    [int]$PortalPort = 8090,
    [int]$PortStart = 30000,
    [int]$PortEnd = 30149,
    [switch]$Remove,
    [switch]$Check,
    [switch]$PortalOnly
)

$ErrorActionPreference = "Stop"

$portalRule = "DevHub Portal"
$workspaceRule = "DevHub Workspaces"
$wslVmCreatorId = "{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}"

function Get-WslMode([string]$name) {
    # wslinfo exists on WSL 2.x+. Older versions do not, and only nat exists there.
    $mode = (& wsl -d $name -- wslinfo --networking-mode 2>$null) -join " "
    $mode = $mode.Trim()
    if ($mode -in @("mirrored", "nat")) { return $mode }
    return "nat"
}

function Get-ConfigMode {
    $path = Join-Path $env:USERPROFILE ".wslconfig"
    if (-not (Test-Path $path)) { return @{ networking = $null; firewall = $null } }
    $text = Get-Content $path -Raw
    $networking = if ($text -match "(?m)^\s*networkingMode\s*=\s*(\S+)") { $Matches[1] } else { $null }
    $firewall = if ($text -match "(?m)^\s*firewall\s*=\s*(\S+)") { $Matches[1] } else { $null }
    return @{ networking = $networking; firewall = $firewall }
}

function Remove-Proxy([int]$port) {
    & netsh interface portproxy delete v4tov4 listenport=$port listenaddress=0.0.0.0 2>$null | Out-Null
}

function Add-Proxy([int]$port, [string]$target) {
    Remove-Proxy $port
    & netsh interface portproxy add v4tov4 listenport=$port listenaddress=0.0.0.0 connectport=$port connectaddress=$target | Out-Null
}

function Test-LocalUrl([string]$url) {
    # Invoke-WebRequest can hang on localhost in this environment, so use curl.exe.
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    if ($curl) {
        $code = (& $curl.Source -sS -m 5 -o NUL -w "%{http_code}" $url 2>$null)
        if ($LASTEXITCODE -eq 0) { return "HTTP $code" }
        return "unreachable"
    }
    try {
        $client = [System.Net.Sockets.TcpClient]::new()
        $client.Connect("127.0.0.1", ([uri]$url).Port)
        $client.Close()
        return "tcp open"
    } catch {
        return "unreachable"
    }
}

$mode = Get-WslMode $Distro
$config = Get-ConfigMode

if ($Check) {
    $wslIp = (((& wsl -d $Distro -- hostname -I 2>$null) -join " ").Trim() -split "\s+")[0]
    Write-Host "distro:            $Distro"
    Write-Host "wsl networking:    $mode"
    Write-Host ".wslconfig:        networkingMode=$($config.networking) firewall=$($config.firewall)"
    Write-Host "wsl ip:            $wslIp"
    Write-Host "portal (localhost): $(Test-LocalUrl "http://localhost:$PortalPort/healthz")"
    Write-Host "portal (wsl ip):    $(Test-LocalUrl "http://${wslIp}:$PortalPort/healthz")"
    Write-Host "proxy entries:"
    $proxy = & netsh interface portproxy show v4tov4
    if ($proxy -match "808|809|300") { $proxy | Where-Object { $_ -match "80[89]0|30\d{3}" } } else { Write-Host "  (none)" }
    Write-Host "firewall rules:"
    $rules = Get-NetFirewallRule -DisplayName "DevHub *" -ErrorAction SilentlyContinue
    if ($rules) { $rules | Select-Object DisplayName, Enabled, Direction, Action | Format-Table -AutoSize | Out-String } else { Write-Host "  (none)" }
    return
}

$principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this script from an elevated PowerShell (Administrator), or use -Check."
}

$hasHyperVRules = [bool](Get-Command New-NetFirewallHyperVRule -ErrorAction SilentlyContinue)

if ($Remove) {
    Get-NetFirewallRule -DisplayName "DevHub *" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    if ($hasHyperVRules) {
        Get-NetFirewallHyperVRule -Name "DevHub*" -ErrorAction SilentlyContinue | Remove-NetFirewallHyperVRule
    }
    Remove-Proxy $PortalPort
    for ($p = $PortStart; $p -le $PortEnd; $p++) { Remove-Proxy $p }
    Write-Host "Removed DevHub portproxy entries and firewall rules."
    return
}

if ($mode -eq "nat") {
    $raw = (& wsl -d $Distro -- hostname -I) 2>$null
    $wslIp = (($raw -join " ").Trim() -split "\s+")[0]
    if (-not $wslIp) {
        throw "Could not determine the WSL IP. Is the '$Distro' distro running?"
    }
    Write-Host "WSL ($Distro) IP: $wslIp (nat mode)"

    Add-Proxy $PortalPort $wslIp
    for ($p = $PortStart; $p -le $PortEnd; $p++) {
        Add-Proxy $p $wslIp
    }
} else {
    Write-Host "WSL ($Distro) is in mirrored mode: no portproxy needed."
    # Drop stale entries left from a previous nat setup.
    Remove-Proxy $PortalPort
    for ($p = $PortStart; $p -le $PortEnd; $p++) { Remove-Proxy $p }
}

Get-NetFirewallRule -DisplayName $portalRule -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName $portalRule -Direction Inbound -Action Allow -Protocol TCP `
    -LocalPort $PortalPort -Profile Any -Description "DevHub portal" | Out-Null

if (-not $PortalOnly) {
    Get-NetFirewallRule -DisplayName $workspaceRule -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -DisplayName $workspaceRule -Direction Inbound -Action Allow -Protocol TCP `
        -LocalPort "$PortStart-$PortEnd" -Profile Any -Description "DevHub workspace ports" | Out-Null
}

if ($mode -eq "mirrored" -and $hasHyperVRules) {
    Get-NetFirewallHyperVRule -Name "DevHub-*" -ErrorAction SilentlyContinue | Remove-NetFirewallHyperVRule
    New-NetFirewallHyperVRule -Name "DevHub-Portal" -DisplayName "DevHub Portal" -Direction Inbound `
        -VMCreatorId $wslVmCreatorId -Protocol TCP -LocalPorts @("$PortalPort") -Action Allow | Out-Null
    if (-not $PortalOnly) {
        New-NetFirewallHyperVRule -Name "DevHub-Workspaces" -DisplayName "DevHub Workspaces" -Direction Inbound `
            -VMCreatorId $wslVmCreatorId -Protocol TCP -LocalPorts @("$PortStart-$PortEnd") -Action Allow | Out-Null
    }
    Write-Host "Added Hyper-V firewall rules for the WSL VM."
}

if ($mode -eq "mirrored" -and $config.firewall -eq "false") {
    Write-Host ""
    Write-Host "NOTE: .wslconfig has firewall=false, so the WSL firewall is disabled and the"
    Write-Host "      Hyper-V rules above are inactive. Remove that line and re-run this script"
    Write-Host "      (then 'wsl --shutdown') to let Windows Firewall filter WSL traffic."
}

Write-Host ""
Write-Host "Published portal:      http://<this-host>:$PortalPort"
if (-not $PortalOnly) { Write-Host "Published workspaces:  TCP $PortStart-$PortEnd" }
if ($mode -eq "nat") {
    Write-Host "Re-run after every WSL restart: the WSL IP changes in nat mode."
}
