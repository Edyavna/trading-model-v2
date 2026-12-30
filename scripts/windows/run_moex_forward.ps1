param(
    [Parameter(Mandatory)][ValidateSet('pre_open','post_main','post_evening','smoke')][string]$Slot,
    [ValidateRange(1,1440)][int]$MaxRuntimeMin = 15
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$base = Join-Path $root 'logs/moex_forward'
$dir = Join-Path $base (Get-Date -Format yyyy-MM-dd)
[IO.Directory]::CreateDirectory($dir) | Out-Null
$log = Join-Path $dir "$Slot.log"
function Send-ForwardAlert {
    try {
        $config = Get-Content -Raw -Encoding UTF8 (Join-Path $env:LOCALAPPDATA 'ml-geek/live_env.json') | ConvertFrom-Json
        $token = $config.TELEGRAM_BOT_TOKEN
        if ($token -and $config.TELEGRAM_CHAT_ID) {
            $body = @{ chat_id=$config.TELEGRAM_CHAT_ID; text="MOEX ISS $Slot failed ($code)" }
            Invoke-RestMethod -Method Post -Uri "https://api.telegram.org/bot$token/sendMessage" -Body $body -TimeoutSec 10 -MaximumRedirection 0 -WarningAction SilentlyContinue | Out-Null
        }
    } catch { return }
}
$code = 1
$lock = $null
$previousToken = $env:MOEX_ALGOPACK_TOKEN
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
    $lock = [IO.File]::Open((Join-Path $base 'forward.lock'),'OpenOrCreate','ReadWrite','None')
    $env:UV_PROJECT_ENVIRONMENT = Join-Path $root 'build/moex-venv'
    $credentialFile = Join-Path $env:LOCALAPPDATA 'ml-geek/MoexAlgoPackToken.xml'
    if ([string]::IsNullOrWhiteSpace($previousToken) -and (Test-Path -LiteralPath $credentialFile)) {
        $secret = (Import-Clixml -LiteralPath $credentialFile).Password
        $env:MOEX_ALGOPACK_TOKEN = [Net.NetworkCredential]::new('', $secret).Password
        if ([string]::IsNullOrWhiteSpace($env:MOEX_ALGOPACK_TOKEN)) { throw 'Invalid MOEX credential' }
    }
    $launcher = (Get-Command py.exe).Source
    $arguments = "-3.13 -m uv run --locked python -m trading_model.live.collect_moex_forward --slot $Slot --extended"
    $stdout = Join-Path $dir "$Slot-$PID.out"
    $p = Start-Process -FilePath $launcher -ArgumentList $arguments -WorkingDirectory $root -WindowStyle Hidden -PassThru -RedirectStandardOutput $stdout
    # Windows PowerShell needs an open handle to retain ExitCode after waiting.
    $null = $p.Handle
    if ($p.WaitForExit($MaxRuntimeMin * 60000)) {
        $p.WaitForExit()
        $code = $p.ExitCode
        if ($null -eq $code) { $code = 1 }
        Get-Content -LiteralPath $stdout | Add-Content -Encoding UTF8 -LiteralPath $log
        Remove-Item -LiteralPath $stdout
    } else {
        $code = 124
        & taskkill.exe /PID $p.Id /T /F 2>&1 | Out-Null
    }
} catch { $code = 1 }
finally {
    $env:MOEX_HTTPS_PROXY = $previousProxy
    $env:MOEX_ALGOPACK_TOKEN = $previousToken
    if ($lock) { $lock.Dispose() }
}
Add-Content -Encoding UTF8 -LiteralPath $log -Value "$(Get-Date -Format o) exit=$code"
if ($code -ne 0) { Send-ForwardAlert }
exit $code
