<#
.SYNOPSIS
Pin a test guest's clock to one fixed moment for a capture session, so every language's taskbar clock
reads the same (D-125).

.DESCRIPTION
Registers a SYSTEM scheduled task that sets the clock every 15 seconds, started now and again at every
boot, so it outlasts the guest restarts between languages and wins over the boot-time "Clock resync"
task. Use it only in a throwaway session (vm/app-test/capture-locales.sh does): the session's rollback
removes the task. Pick a date after the session's real start, so certificates issued during the
session are already valid at the pinned time.

.PARAMETER At
The moment to pin, as an ISO date and time in the guest's time zone, for example 2026-12-10T10:30:00.
#>
param(
    [Parameter(Mandatory)]
    [string]$At
)
$ErrorActionPreference = 'Stop'

$command = "while (`$true) { Set-Date -Date ([datetime]'$At') | Out-Null; Start-Sleep -Seconds 15 }"
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -Command `"$command`""
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'Pin capture clock' -Action $action -Trigger $trigger -Settings $settings -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
Start-ScheduledTask -TaskName 'Pin capture clock'
Start-Sleep -Seconds 3
"clock: $(Get-Date -Format 'yyyy-MM-dd HH:mm')"
