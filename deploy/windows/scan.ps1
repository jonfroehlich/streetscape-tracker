# The Windows half of the scheduled Mapillary discovery scan (issue #383).
# Task Scheduler runs it once a day:
#
#   scan.ps1 -Distro NAME -State LINUX_PATH
#
# It starts STATE/scan.sh inside WSL, waits for it, opens any report page the run
# wrote, and announces a failure. The announcing is done HERE, so a WSL that will
# not start, a broken Python and a broken checkout are all announced. That is also
# why register.ps1 installs this file as a copy on the Windows disk.
#
# Keep this file ASCII: Windows PowerShell 5.1 misreads UTF-8 without a BOM.

param(
    [Parameter(Mandatory)] [string] $Distro,
    [Parameter(Mandatory)] [string] $State,
    # The rest are here for the tests.
    [string] $Wsl = 'wsl.exe',
    # Both are names Microsoft's WSL pages use for a distribution's files.
    [string[]] $Share = ('\\wsl.localhost\', '\\wsl$\' | ForEach-Object { $_ + $Distro + $State.Replace('/', '\') }),
    [double] $StartMinutes = 5,
    [double] $ScanMinutes = 180,
    [double] $NoticeMinutes = 60
)
$ErrorActionPreference = 'Stop'

function Start-Linux([string] $Command) {
    # WSL's own errors come from wsl.exe, not from Linux, so they are kept here.
    $process = Start-Process $Wsl "--distribution `"$Distro`" --exec $Command" -PassThru -NoNewWindow `
        -RedirectStandardOutput (Join-Path $PSScriptRoot 'wsl-output.txt') `
        -RedirectStandardError (Join-Path $PSScriptRoot 'wsl-errors.txt')
    $null = $process.Handle  # Windows PowerShell gives no ExitCode later without this
    $process
}

function Get-Page {
    $history = Join-Path $root 'history'
    if (Test-Path $history) {
        Get-ChildItem $history -Recurse -Filter 'report.html' | ForEach-Object { $_.FullName }
    }
}

function Show-Notice([string] $Text) {
    # In its own process, closed after an hour, so that nothing about a notice can
    # hold up this task: while it runs, no later day's run starts.
    $env:SCAN_NOTICE = $Text
    $file = Join-Path $PSScriptRoot 'notice.ps1'
    $process = Start-Process (Get-Process -Id $PID).Path `
        "-NoProfile -ExecutionPolicy Bypass -File `"$file`"" -PassThru -NoNewWindow
    if (-not $process.WaitForExit([int] ($NoticeMinutes * 60000))) { $process.Kill() }
}

$code = 1
$reason = "See $State/scan.log in $Distro"
try {
    # A WSL that cannot start may fail or may hang, so it is tried on its own first.
    $probe = Start-Linux '/bin/true'
    if (-not $probe.WaitForExit([int] ($StartMinutes * 60000))) {
        $probe.Kill()
        throw "WSL did not start in $StartMinutes minutes"
    }
    if ($probe.ExitCode -ne 0) { throw "WSL did not start: exit $($probe.ExitCode)" }

    $root = $Share | Where-Object { Test-Path $_ -ErrorAction SilentlyContinue } | Select-Object -First 1
    if (-not $root) { throw "Windows cannot see the state directory at $($Share -join ' or ')" }

    $before = @(Get-Page)
    $began = Get-Date
    $scan = Start-Linux "/bin/sh `"$State/scan.sh`""
    $wait = $ScanMinutes
    while (-not $scan.WaitForExit([int] ($wait * 60000))) {
        # Said, not stopped, and said every day: no later day's run starts until it ends.
        Show-Notice "Still running since $began. $reason"
        $wait = 8 * $ScanMinutes  # a day
    }
    $code = $scan.ExitCode
    Get-Page | Where-Object { $before -notcontains $_ } | ForEach-Object { Invoke-Item -LiteralPath $_ }
}
catch {
    $reason = "$_. $reason, and wsl-*.txt in $PSScriptRoot"
    if ($code -eq 0) { $code = 1 }
}
if ($code -eq 3) { Show-Notice "The report was kept here but not stored on GitHub. $reason" }
elseif ($code -ne 0) { Show-Notice "Scan failed, exit $code. $reason" }
exit $code
