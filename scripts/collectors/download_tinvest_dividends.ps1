param(
    [string] $CAFile,
    [switch] $Probe
)

$ErrorActionPreference = 'Stop'
$root = Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')
$credential = Join-Path $env:LOCALAPPDATA 'ml-geek/TInvestToken.xml'
$previousToken = $env:TINVEST_TOKEN
try {
    if (-not $env:TINVEST_TOKEN) {
        $secret = Import-Clixml -LiteralPath $credential
        $env:TINVEST_TOKEN = [System.Net.NetworkCredential]::new('', $secret).Password
    }
    $arguments = @()
    if ($CAFile) { $arguments += @('--ca-file', $CAFile) }
    if ($Probe) { $arguments += '--probe' }
    Push-Location $root
    try {
        py -3.13 -m uv run --locked python scripts/collectors/download_tinvest_dividends.py @arguments
        if ($LASTEXITCODE -ne 0) { throw 'Read-only dividend download failed.' }
    } finally { Pop-Location }
} finally { $env:TINVEST_TOKEN = $previousToken }
