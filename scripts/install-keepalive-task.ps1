# Register (or remove) the logon task that keeps the devhub WSL VM alive.
#
#   .\scripts\install-keepalive-task.ps1              # register and start now
#   .\scripts\install-keepalive-task.ps1 -Remove      # unregister
#   .\scripts\install-keepalive-task.ps1 -Check       # show current state
#   .\scripts\install-keepalive-task.ps1 -StartupFolder  # fallback if denied
#
# Runs as the current user at logon. No elevation is needed for a task that
# runs as yourself.

[CmdletBinding()]
param(
    [string]$Distro = "devhub",
    [string]$TaskName = "DevHub KeepAlive",
    [switch]$Remove,
    [switch]$Check,
    [switch]$StartupFolder
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$script = Join-Path $PSScriptRoot "keepalive.ps1"
$shortcut = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup\DevHub KeepAlive.cmd"

if ($Remove) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    if (Test-Path $shortcut) { Remove-Item $shortcut -Force }
    Write-Host "Removed the '$TaskName' task and the startup entry."
    return
}

if ($Check) {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($task) {
        Write-Host "task: $($task.TaskName) state=$($task.State)"
        $task.Triggers | ForEach-Object { Write-Host "  trigger: $($_.CimClass.CimClassName)" }
    } else {
        Write-Host "task: (none)"
    }
    Write-Host "startup entry: $(if (Test-Path $shortcut) { 'present' } else { 'none' })"
    return
}

if ($StartupFolder) {
    Set-Content -Path $shortcut -Encoding ASCII -Value @"
@echo off
start "" /min powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$script" -Distro $Distro
"@
    Write-Host "Added startup entry: $shortcut"
    return
}

$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument `
    "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`" -Distro $Distro"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -StartWhenAvailable

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Description "Keeps the $Distro WSL VM and the DevHub portal running." | Out-Null
Start-ScheduledTask -TaskName $TaskName
$task = Get-ScheduledTask -TaskName $TaskName
Write-Host "Registered '$TaskName' (state=$($task.State)) for logon as $env:USERNAME."
