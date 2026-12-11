param(
    [Parameter(Mandatory)][ValidateSet('Warmup','L2','L2Smoke','ShortOpen','ShortMid','ShortClose','PostMarket','Probe')]
    [string] $Job,
    [ValidateRange(1,900)][int] $MaxRuntimeMin = 20
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$homePath = Join-Path $env:LOCALAPPDATA 'ml-geek'
$localDay = [DateTimeOffset]::UtcNow.ToOffset([TimeSpan]::FromHours(3)).ToString('yyyy-MM-dd')
$logDir = Join-Path $homePath "logs/$localDay"
$lockDir = Join-Path $homePath 'locks'
New-Item -ItemType Directory -Force -Path $logDir,$lockDir | Out-Null
$lockPath = Join-Path $lockDir "$Job.lock"
try {
    $jobLock = [IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None')
} catch [IO.IOException] {
    if (($_.Exception.HResult -band 0xFFFF) -eq 32) { exit 0 }
    throw
}
$jobLock.SetLength(0)
$pidBytes = [Text.Encoding]::ASCII.GetBytes([string]$PID)
$jobLock.Write($pidBytes, 0, $pidBytes.Length)
$jobLock.Flush()

$jobs = @{
    Warmup = 'warmup_instruments'; L2 = 'collect_orderbook_l2'
    L2Smoke = 'collect_orderbook_l2 --once'
    ShortOpen = 'collect_short_availability open'
    ShortMid = 'collect_short_availability mid'
    ShortClose = 'collect_short_availability close'
    PostMarket = 'post_market'; Probe = 'warmup_instruments --probe'
}
$keys = @('TINVEST_TOKEN','TINVEST_CA_FILE','TINVEST_PAPER_ACCOUNT_ID','TELEGRAM_BOT_TOKEN','TELEGRAM_CHAT_ID')
$saved = @{}
foreach ($key in $keys) { $saved[$key] = [Environment]::GetEnvironmentVariable($key,'Process') }
$exitCode = 1
$rows = 0
$errors = 1
$status = 'startup_failure'
$child = $null
$tag = [Guid]::NewGuid().ToString('N')
$outFile = Join-Path $logDir "$Job-$tag.out"
$errFile = Join-Path $logDir "$Job-$tag.err"
$logFile = Join-Path $logDir "$Job.log"
$healthFile = Join-Path $homePath "health_status-$Job.json"
$healthTemp = "$healthFile.$tag.tmp"
try {
    $config = Join-Path $homePath 'live_env.json'
    if (Test-Path -LiteralPath $config) {
        $local = Get-Content -Raw -LiteralPath $config | ConvertFrom-Json
        foreach ($key in $keys) {
            if ($key -ne 'TINVEST_TOKEN' -and $local.$key) {
                [Environment]::SetEnvironmentVariable($key,[string]$local.$key,'Process')
            }
        }
    }
    if (-not $env:TINVEST_TOKEN) {
        $secret = Import-Clixml -LiteralPath (Join-Path $homePath 'TInvestToken.xml')
        $env:TINVEST_TOKEN = [Net.NetworkCredential]::new('', $secret).Password
    }
    if (-not $env:TINVEST_CA_FILE) {
        $env:TINVEST_CA_FILE = Join-Path $root 'configs/Russian_Trusted_Root_CA.cer'
    }
    $launcher = (Get-Command py.exe -ErrorAction Stop).Source
    $argsText = "-3.13 -m uv run --locked python -m trading_model.live." + $jobs[$Job]
    $child = Start-Process -FilePath $launcher -ArgumentList $argsText -WorkingDirectory $root `
        -RedirectStandardOutput $outFile -RedirectStandardError $errFile -WindowStyle Hidden -PassThru
    $null = $child.Handle
    if (-not $child.WaitForExit($MaxRuntimeMin * 60000)) {
        taskkill.exe /PID $child.Id /T /F | Out-Null
        $status = 'timeout'
    } else {
        $child.Refresh()
        $exitCode = if ($null -eq $child.ExitCode) { 1 } else { [int]$child.ExitCode }
        $status = if ($exitCode -eq 0) { 'ok' } else { 'job_failed' }
        $summary = Get-Content -LiteralPath $outFile -Tail 1
        if ($summary -and $summary.StartsWith('{')) {
            $result = $summary | ConvertFrom-Json
            $rows = [int]$result.rows_written
            $errors = [int]$result.errors_count
            if ($exitCode -eq 0) { $status = $result.status }
        }
    }
} catch {
    $exitCode = 1
    $status = 'runner_error_' + $_.Exception.GetType().Name
} finally {
    try {
        $old = if (Test-Path -LiteralPath $healthFile) {
            Get-Content -Raw -LiteralPath $healthFile | ConvertFrom-Json
        }
        $now = [DateTimeOffset]::UtcNow.ToString('o')
        $lastOk = if ($exitCode -eq 0 -and $rows -gt 0) { $now } elseif ($old -and $old.last_ok_utc -is [string]) { $old.last_ok_utc } else { $null }
        $health = @{last_ok_utc=$lastOk; last_run_utc=$now; last_exit_code=$exitCode
            rows_written=$rows; errors_count=$errors; status=$status}
        $health | ConvertTo-Json | Set-Content -Encoding UTF8 -LiteralPath $healthTemp
        Move-Item -Force -LiteralPath $healthTemp -Destination $healthFile
        if ($Job -eq 'L2') {
            $artifactDir = Join-Path $root 'artifacts'
            New-Item -ItemType Directory -Force -Path $artifactDir | Out-Null
            $collectorStatus = Join-Path $artifactDir 'live_collector_status.json'
            [IO.File]::WriteAllText("$collectorStatus.$tag.tmp", ($health | ConvertTo-Json))
            Move-Item -Force -LiteralPath "$collectorStatus.$tag.tmp" -Destination $collectorStatus
        }
        foreach ($streamFile in @($outFile,$errFile)) {
            if (Test-Path -LiteralPath $streamFile) {
                Get-Content -LiteralPath $streamFile | Add-Content -LiteralPath $logFile
                Remove-Item -LiteralPath $streamFile
            }
        }
        Add-Content -LiteralPath $logFile -Value "$now exit=$exitCode rows=$rows errors=$errors status=$status"
        if ($env:TELEGRAM_BOT_TOKEN -and $env:TELEGRAM_CHAT_ID -and ($exitCode -ne 0 -or ($Job -eq 'PostMarket' -and $status -ne 'non_trading_day'))) {
            try {
                Invoke-RestMethod -Method Post -TimeoutSec 5 `
                    -Uri ("https://api.telegram.org/bot{0}/sendMessage" -f $env:TELEGRAM_BOT_TOKEN) `
                    -Body @{chat_id=$env:TELEGRAM_CHAT_ID; text="ML Geek $Job $localDay status=$status rows=$rows errors=$errors"} | Out-Null
            } catch {
                Add-Content -LiteralPath $logFile -Value 'Telegram delivery failed'
            }
        }
    } finally {
        foreach ($key in $keys) { [Environment]::SetEnvironmentVariable($key,$saved[$key],'Process') }
        $jobLock.Dispose()
    }
}
exit $exitCode
