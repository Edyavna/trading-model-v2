param([switch]$AllowMarketHours)
$ErrorActionPreference = 'Stop'
function Test-Market([datetime]$Time) {
    $minute = $Time.Hour * 60 + $Time.Minute
    return ([int]$Time.DayOfWeek -in 1..5 -and $minute -ge 560 -and $minute -le 1215)
}
# Clock
$now = [TimeZoneInfo]::ConvertTimeBySystemTimeZoneId([datetime]::UtcNow, 'Russian Standard Time')
if ((Test-Market $now) -and !$AllowMarketHours) {
    throw 'Blocked Mon-Fri 09:20-20:15 MSK to protect Live L2. Override: -AllowMarketHours'
}
$root = (Resolve-Path "$PSScriptRoot/../..").Path
$previous = $env:MOEX_ALGOPACK_TOKEN
$p = $null
$previousProxy = $env:MOEX_HTTPS_PROXY
try {
    if ($null -eq $previousProxy) {
        $configPath = Join-Path $env:LOCALAPPDATA 'ml-geek/live_env.json'
        if (Test-Path -LiteralPath $configPath) {
            try {
                $env:MOEX_HTTPS_PROXY = (Get-Content -Raw -Encoding UTF8 -LiteralPath $configPath | ConvertFrom-Json).MOEX_HTTPS_PROXY
            } catch { throw 'Invalid local MOEX configuration' }
        }
    }
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = (Get-Command uv -CommandType Application).Source
    $info.WorkingDirectory = $root
    $info.UseShellExecute = $false
    $cli = foreach ($arg in $args) {
        $value = $arg -join ','
        if ($value -notmatch '^[a-zA-Z0-9_,=-]+$') { throw 'Invalid argument' }
        $value
    }
    $info.Arguments = 'run --locked python scripts/collectors/download_algopack_eq_dev.py ' + ($cli -join ' ')
    if ($cli -notcontains '--build') {
        $cred = Import-Clixml -LiteralPath "$env:LOCALAPPDATA/ml-geek/MoexAlgoPackToken.xml"
        $env:MOEX_ALGOPACK_TOKEN = $cred.GetNetworkCredential().Password
    }
    $info.EnvironmentVariables['UV_PROJECT_ENVIRONMENT'] = "$root/build/moex-venv"
    $info.EnvironmentVariables['MOEX_ALGOPACK_TOKEN'] = $env:MOEX_ALGOPACK_TOKEN
    $p = [Diagnostics.Process]::Start($info)
    $null = $p.Handle
    $p.WaitForExit()
    $code = $p.ExitCode
} finally {
    $env:MOEX_HTTPS_PROXY = $previousProxy
    $env:MOEX_ALGOPACK_TOKEN = $previous
    if ($null -ne $p) { $p.Dispose() }
}
exit $code
