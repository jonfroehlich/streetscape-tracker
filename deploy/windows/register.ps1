# Install the daily task of the Mapillary discovery scan (issue #383), or replace it:
#
#   register.ps1 -Distro NAME -State LINUX_PATH
#
# Copies scan.ps1 and notice.ps1 to the Windows disk and registers the task for the
# user who runs this. The task ticks daily; the scan decides whether a frame is due.
# README.md beside this says why each setting is what it is.

param(
    [Parameter(Mandatory)] [string] $Distro,
    [Parameter(Mandatory)] [string] $State
)
$ErrorActionPreference = 'Stop'
if ($State -notmatch '^/(?!mnt/)') { throw "$State is not a path on WSL's own disk" }

$folder = Join-Path $env:LOCALAPPDATA 'streetscape-discovery'
$null = New-Item -ItemType Directory -Force $folder
foreach ($name in 'scan.ps1', 'notice.ps1') {
    Copy-Item (Join-Path $PSScriptRoot $name) $folder -Force
}

$arguments = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden ' +
    "-File `"$(Join-Path $folder 'scan.ps1')`" -Distro `"$Distro`" -State `"$State`""
$settings = @{
    StartWhenAvailable         = $true              # a start missed while asleep runs late
    MultipleInstances          = 'IgnoreNew'        # never a second one
    ExecutionTimeLimit         = [TimeSpan]::Zero   # no limit; the default kills it at 3 days
    AllowStartIfOnBatteries    = $true              # a UPS can count as a battery
    DontStopIfGoingOnBatteries = $true
}
$task = @{
    TaskName  = 'streetscape-mapillary-discovery'
    Action    = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments
    Trigger   = New-ScheduledTaskTrigger -Daily -At '10:37'
    # Only while this user is logged on: WSL's distributions are this user's, and a
    # task without a desktop can show neither the notice nor the report.
    Principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive
    Settings  = New-ScheduledTaskSettingsSet @settings
}
Register-ScheduledTask @task -Force
