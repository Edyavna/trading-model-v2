param([switch]$Install)
$ErrorActionPreference = 'Stop'
if ($Install) {
    if ((Get-TimeZone).Id -ne 'Russian Standard Time') { throw 'MSK timezone required' }
    $account = [Environment]::UserName
    if ($env:USERDOMAIN) { $account = "$env:USERDOMAIN\$account" }
    $principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -WakeToRun -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $arguments = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}"' -f $PSCommandPath
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments
    $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At '12:30'
    Register-ScheduledTask -TaskPath '\MLGeekForward\' -TaskName 'CbrDaily' -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
    exit 0
}
$previous = $env:UV_PROJECT_ENVIRONMENT
$code = 1
Push-Location (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
try {
    $env:UV_PROJECT_ENVIRONMENT = Join-Path $PWD.Path 'build/cbr-venv'
    & py.exe -3.13 -m uv run --locked python -m trading_model.live.collect_cbr_daily
    $code = $LASTEXITCODE
} catch {
    Write-Output 'CBR runner failed'
} finally {
    $env:UV_PROJECT_ENVIRONMENT = $previous
    Pop-Location
}
exit $code
