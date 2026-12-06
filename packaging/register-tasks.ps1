# register-tasks.ps1 — sets up the two tasks the Windows player updates
# with (2026-11-30). Run by the installer, as an administrator:
#
#   "Krevon Player Update"  runs apply-update.ps1 as SYSTEM. Signed-in
#                           users may start it (only start it: what it
#                           runs is fixed, in Program Files, and installs
#                           nothing that is not signed with Krevon's key).
#   "Krevon Player Start"   starts the player in the signed-in user's
#                           session; the updater runs it when it is done.
#
# Run again by every install, so an update keeps both current.

param([Parameter(Mandatory = $true)][string]$App)

$ErrorActionPreference = "Stop"
$ps = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$updater = Join-Path $App "updater\apply-update.ps1"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew

# What the SYSTEM task runs (apply-update.ps1, the release key) lives in
# {app}\updater. Lock that folder whatever {app} inherits: SYSTEM and
# administrators full control, users read and run only, nothing inherited
# from above (an install folder outside Program Files can give every user
# write access). The grant is inheritable, set on the folder only; the
# files inside are then reset to inherit just that. SIDs, so it works in
# any Windows language. If the folder can't be locked, the update task is
# removed rather than left running a script users could change.
$updaterDir = Join-Path $App "updater"
$locked = $false
try {
    & icacls.exe $updaterDir /grant:r "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-32-545:(OI)(CI)RX" /Q | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "icacls grant exit $LASTEXITCODE" }
    & icacls.exe $updaterDir /inheritance:r /Q | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "icacls inheritance exit $LASTEXITCODE" }
    & icacls.exe (Join-Path $updaterDir "*") /reset /T /C /Q | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "icacls reset exit $LASTEXITCODE" }
    $locked = $true
} catch {
    Write-Warning "could not lock $updaterDir ($_); updates are switched off"
}

if ($locked) {
    $action = New-ScheduledTaskAction -Execute $ps `
        -Argument ("-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"{0}`"" -f $updater)
    $principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
    Register-ScheduledTask -TaskName "Krevon Player Update" -Action $action -Principal $principal `
        -Settings $settings -Description "Installs Krevon Player updates the player has downloaded and checked." -Force | Out-Null

    # Read and run for signed-in users; full control for SYSTEM and administrators.
    $service = New-Object -ComObject Schedule.Service
    $service.Connect()
    $task = $service.GetFolder("\").GetTask("Krevon Player Update")
    $task.SetSecurityDescriptor("D:(A;;FA;;;SY)(A;;FA;;;BA)(A;;GRGX;;;AU)", 0)
} else {
    Unregister-ScheduledTask -TaskName "Krevon Player Update" -Confirm:$false -ErrorAction SilentlyContinue
}

# The player runs for as long as the TV is on: no time limit. With the
# updater's settings (30 minutes) Task Scheduler closed the player half an
# hour after every update that started it again; it looked like the player
# quitting by itself (2026-12-03: twice in an evening, 30 minutes after
# each start, counting only the time the PC was awake).
$startSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$start = New-ScheduledTaskAction -Execute (Join-Path $App "KrevonPlayer.exe") -WorkingDirectory $App
$users = New-ScheduledTaskPrincipal -GroupId "S-1-5-32-545" -RunLevel Limited
Register-ScheduledTask -TaskName "Krevon Player Start" -Action $start -Principal $users `
    -Settings $startSettings -Description "Starts Krevon Player again after an update." -Force | Out-Null

# Keep the player running, like a TV (krevon/qt/keep_running.py): at every
# sign-in and then once a minute, start "KrevonPlayer.exe --keep-running",
# which leaves at once unless the player is wanted (it was on and its user
# did not close it) and not running. So a player closed by anything but its
# user is back within a minute, and one that was on when the PC shut down
# comes back at the next sign-in (2026-12-03: a TV that closes itself
# isn't really a TV).
$keep = New-ScheduledTaskAction -Execute (Join-Path $App "KrevonPlayer.exe") -Argument "--keep-running" -WorkingDirectory $App
# Two triggers: at sign-in, and every minute from now on. A repeat hung on
# the sign-in trigger only begins at the next sign-in, so after an install
# or an update the task never ran until the PC was signed out and in again
# (2026-12-03, found on the Windows test PC: "never run").
$atLogon = New-ScheduledTaskTrigger -AtLogOn
$everyMinute = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "Krevon Player Keep Running" -Action $keep -Principal $users -Trigger @($atLogon, $everyMinute) `
    -Settings $startSettings -Description "Starts Krevon Player again if something other than its user closed it." -Force | Out-Null

