# Run in an elevated PowerShell. This changes only the named NX Writer rule.
[CmdletBinding(SupportsShouldProcess=$true)]
param(
    [Parameter(Mandatory=$true)][string]$WriterPath,
    [Parameter(Mandatory=$true)][string]$ServerAddress,
    [Parameter(Mandatory=$true)][string]$RemoteSubnet
)
$ErrorActionPreference = 'Stop'
$ruleName = 'NX-Writer-LAN-HTTP-TCP-8765'
try {
    $exe = (Resolve-Path -LiteralPath $WriterPath).Path
    if (!(Test-Path -LiteralPath $exe -PathType Leaf) -or
        [IO.Path]::GetFileName($exe) -ne 'NX-Writer.exe') {
        throw 'WriterPath must point to the LAN HTTP NX-Writer.exe.'
    }
    # Deliberately support only a private /24 on this LAN, not public exposure.
    if ($ServerAddress -notmatch '^(10|172|192)\.\d{1,3}\.\d{1,3}\.\d{1,3}$') {
        throw 'ServerAddress must be a literal private IPv4 address.'
    }
    $ip = [Net.IPAddress]::Parse($ServerAddress)
    $bytes = $ip.GetAddressBytes()
    $private = ($bytes[0] -eq 10) -or
        ($bytes[0] -eq 172 -and $bytes[1] -ge 16 -and $bytes[1] -le 31) -or
        ($bytes[0] -eq 192 -and $bytes[1] -eq 168)
    if (!$private -or $bytes[3] -in @(0,255)) { throw 'Not a usable private LAN address.' }
    $expectedSubnet = '{0}.{1}.{2}.0/24' -f $bytes[0],$bytes[1],$bytes[2]
    if ($RemoteSubnet -ne $expectedSubnet) {
        throw "This setup requires the local /24 subnet: $expectedSubnet"
    }
    $nic = @(Get-NetIPAddress -AddressFamily IPv4 -IPAddress $ServerAddress |
        Where-Object { $_.PrefixLength -eq 24 -and $_.AddressState -eq 'Preferred' })
    if ($nic.Count -ne 1) { throw 'Server address must belong to one active local /24 interface.' }
    $settings = @{
        Enabled = 'True'; Direction = 'Inbound'; Action = 'Allow'; Profile = 'Any'
        Program = $exe; Protocol = 'TCP'; LocalPort = 8765
        LocalAddress = $ServerAddress; RemoteAddress = $RemoteSubnet
        InterfaceAlias = $nic[0].InterfaceAlias; EdgeTraversalPolicy = 'Block'
    }
    if ($PSCmdlet.ShouldProcess("$exe on ${ServerAddress}:8765 from $RemoteSubnet", 'Configure LAN firewall')) {
        $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
        if (!$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
            throw 'Open PowerShell as Administrator and run this command again.'
        }
        $existing = Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue
        if ($existing) {
            Set-NetFirewallRule -Name $ruleName @settings | Out-Null
        } else {
            New-NetFirewallRule -Name $ruleName -DisplayName 'NX Writer LAN HTTP (TCP 8765 only)' @settings | Out-Null
        }
        Write-Output "Configured: http://${ServerAddress}:8765 ; allowed clients: $RemoteSubnet"
        Write-Output "Program: $exe"
        Write-Output "Undo (Administrator): Remove-NetFirewallRule -Name '$ruleName'"
    }
} catch {
    Write-Error -ErrorRecord $_ -ErrorAction Continue
    exit 1
}
