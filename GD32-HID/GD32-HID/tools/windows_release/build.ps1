[CmdletBinding()]
param(
    [ValidateSet('both', 'full', 'customer')][string]$Role = 'both',
    [switch]$VerifyOnly,
    [switch]$StageOnly
)
$ErrorActionPreference = 'Stop'
$python = Join-Path (Split-Path $PSScriptRoot) '.venv/Scripts/python.exe'
$cliArgs = @('-B', '-E', '-s', (Join-Path $PSScriptRoot 'build.py'), '--role', $Role)
if ($VerifyOnly) { $cliArgs += '--verify-only' }
if ($StageOnly) { $cliArgs += '--stage-only' }
& $python @cliArgs
exit $LASTEXITCODE
