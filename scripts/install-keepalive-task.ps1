# Register (or remove) the task that keeps the devhub WSL VM alive.
# Triggers: at boot, at logon, and every hour (re-arm if the keeper died).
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
# Logon-only proved fragile: a shutdown kills the keeper (last result
# 0xC000013A) and the task never re-arms until the next interactive logon.
# Boot + hourly repetition re-arm it even after a reboot or a killed keeper;
# IgnoreNew keeps the one live keeper while its sleep 3600 round is running.
# AtStartup needs "log on as a batch job" rights (registration is denied
# without them); the hourly repetition re-arms the keeper soon after boot.
$triggers = @(
    New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    New-ScheduledTaskTrigger -Once -At (Get-Date) `
        -RepetitionInterval (New-TimeSpan -Hours 1)
)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -StartWhenAvailable `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers -Settings $settings `
    -Description "Keeps the $Distro WSL VM and the DevHub portal running (boot, logon, hourly)." | Out-Null
Start-ScheduledTask -TaskName $TaskName
$task = Get-ScheduledTask -TaskName $TaskName
Write-Host "Registered '$TaskName' (state=$($task.State)): logon + hourly, as $env:USERNAME."
