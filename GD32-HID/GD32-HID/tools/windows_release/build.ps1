[CmdletBinding()]
param(
    [ValidateSet('both', 'full', 'customer', 'commercial', 'nodisk')][string]$Role = 'both',
    [switch]$NoUsbDisk,
    [switch]$VerifyOnly,
    [switch]$StageOnly,
    [string]$BootloaderTemplate,
    [string]$ReuseBootloader,
    [string]$LicensePublicKey,
    [string]$SmokeLicense,
    [string]$SmokeFleetKey
)
$ErrorActionPreference = 'Stop'
$python = Join-Path (Split-Path $PSScriptRoot) '.venv/Scripts/python.exe'
$cliArgs = @('-B', '-E', '-s', (Join-Path $PSScriptRoot 'build.py'), '--role', $Role)
if ($VerifyOnly) { $cliArgs += '--verify-only' }
if ($NoUsbDisk) { $cliArgs += '--no-usb-disk' }
if ($StageOnly) { $cliArgs += '--stage-only' }
if ($BootloaderTemplate) { $cliArgs += @('--bootloader-template', $BootloaderTemplate) }
if ($ReuseBootloader) { $cliArgs += @('--reuse-bootloader', $ReuseBootloader) }
if ($LicensePublicKey) { $cliArgs += @('--license-public-key', $LicensePublicKey) }
if ($SmokeLicense) { $cliArgs += @('--smoke-license', $SmokeLicense) }
if ($SmokeFleetKey) { $cliArgs += @('--smoke-fleet-key', $SmokeFleetKey) }
& $python @cliArgs
exit $LASTEXITCODE
