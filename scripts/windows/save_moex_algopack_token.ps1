param([SecureString]$SecureToken)
$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT') { throw 'Windows DPAPI required' }
try {
    if ($null -eq $SecureToken) {
        $SecureToken = Read-Host 'MOEX AlgoPack token' -AsSecureString
    }
    if (!$SecureToken.Length -or [string]::IsNullOrWhiteSpace([Net.NetworkCredential]::new('', $SecureToken).Password)) {
        throw 'Empty credential'
    }
    $dir = Join-Path $env:LOCALAPPDATA 'ml-geek'
    [IO.Directory]::CreateDirectory($dir) | Out-Null
    $path = Join-Path $dir 'MoexAlgoPackToken.xml'
    $credential = [PSCredential]::new('MOEX_ALGOPACK_TOKEN', $SecureToken)
    $credential | Export-Clixml -LiteralPath $path
} catch { throw 'Cannot save MOEX credential' }
