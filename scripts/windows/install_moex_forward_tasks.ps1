$ErrorActionPreference = 'Stop'
if ((Get-TimeZone).Id -ne 'Russian Standard Time') { throw 'MSK timezone required' }
$runner = (Resolve-Path (Join-Path $PSScriptRoot 'run_moex_forward.ps1')).Path
$account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
foreach ($spec in 'PreOpen pre_open 08:45','PostMain post_main 18:55','PostEvening post_evening 23:55') {
    $name,$slot,$at = $spec.Split(' ')
    $arguments = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}" -Slot {1}' -f $runner,$slot
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments
    $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $at
    Register-ScheduledTask -TaskPath '\MLGeekForward\' -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
}
