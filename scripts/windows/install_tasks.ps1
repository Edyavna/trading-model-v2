param([switch] $L2Only, [switch] $StartNow)
$ErrorActionPreference = 'Stop'
$runner = Join-Path $PSScriptRoot 'run_job.ps1'
$account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$msk = [TimeZoneInfo]::FindSystemTimeZoneById('Russian Standard Time')
if ([TimeZoneInfo]::Local.Id -ne $msk.Id) {
    throw 'Set the Task Scheduler host timezone to Russian Standard Time (Moscow).'
}
$service = New-Object -ComObject 'Schedule.Service'
$service.Connect()
$taskRoot = $service.GetFolder('\')
try { $null = $service.GetFolder('\MLGeek') } catch { $null = $taskRoot.CreateFolder('MLGeek') }
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
$jobs = @(
    @{Name='Warmup'; At='09:30'; Minutes=15},
    @{Name='L2'; At='09:57'; Minutes=620},
    @{Name='PostMarket'; At='20:00'; Minutes=90}
)
if (-not $L2Only) {
    $jobs += @(
        @{Name='ShortOpen'; At='09:59:30'; Minutes=12},
        @{Name='ShortMid'; At='13:59:30'; Minutes=12},
        @{Name='ShortClose'; At='18:34:30'; Minutes=12}
    )
}
foreach ($job in $jobs) {
    $name = $job.Name
    $at = [datetime]::Today.Add([timespan]::Parse($job.At))
    if ($at -le [datetime]::Now) { $at = $at.AddDays(1) }
    $trigger = New-ScheduledTaskTrigger -Daily -At $at
    $trigger.StartBoundary = $at.ToString("yyyy-MM-dd'T'HH:mm:ss")
    $arguments = '-NoProfile -File "{0}" -Job {1} -MaxRuntimeMin {2}' -f $runner,$name,$job.Minutes
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments
    $limit = New-TimeSpan -Minutes ($job.Minutes + 1)
    $settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -MultipleInstances IgnoreNew `
        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit $limit `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskPath '\MLGeek\' -TaskName $name -Action $action -Trigger $trigger `
        -Settings $settings -Principal $principal -Force | Out-Null
}
if ($StartNow) {
    Start-ScheduledTask -TaskPath '\MLGeek\' -TaskName 'L2'
}
