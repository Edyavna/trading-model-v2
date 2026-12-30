param([switch]$Install)
$ErrorActionPreference = 'Stop'
if ($Install) {
    if ((Get-TimeZone).Id -ne 'Russian Standard Time') { throw 'MSK timezone required' }
    $account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -WakeToRun -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $arguments = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}"' -f $PSCommandPath
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments
    $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At '09:10'
    Register-ScheduledTask -TaskPath '\MLGeekForward\' -TaskName 'TInvestRef' -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
    exit 0
}
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$homePath = Join-Path $env:LOCALAPPDATA 'ml-geek'
$keys = @('TINVEST_TOKEN','TINVEST_HTTPS_PROXY','TINVEST_CA_FILE','UV_PROJECT_ENVIRONMENT')
$previous = @{}
foreach ($key in $keys) { $previous[$key] = [Environment]::GetEnvironmentVariable($key,'Process') }
$code = 1
Push-Location $root
try {
    $config = Join-Path $homePath 'live_env.json'
    if (Test-Path -LiteralPath $config) {
        $values = Get-Content -Raw -Encoding UTF8 -LiteralPath $config | ConvertFrom-Json
        foreach ($key in 'TINVEST_HTTPS_PROXY','TINVEST_CA_FILE') {
            if ($values.$key) { [Environment]::SetEnvironmentVariable($key,[string]$values.$key,'Process') }
        }
    }
    if (-not $env:TINVEST_TOKEN) {
        $secret = Import-Clixml -LiteralPath (Join-Path $homePath 'TInvestToken.xml')
        $env:TINVEST_TOKEN = [Net.NetworkCredential]::new('', $secret).Password
    }
    $env:UV_PROJECT_ENVIRONMENT = Join-Path $root 'build/reference-venv'
    & py.exe -3.13 -m uv run --locked python -m trading_model.live.collect_tinvest_reference
    $code = $LASTEXITCODE
} catch {
    Write-Output 'Reference runner failed'
} finally {
    foreach ($key in $keys) { [Environment]::SetEnvironmentVariable($key,$previous[$key],'Process') }
    Pop-Location
}
exit $code
