<#
.SYNOPSIS
Give a temporary copy of win11 its own address, taken from its network card.

.DESCRIPTION
The private bridge has no DHCP, so win11 keeps a fixed address inside Windows. Copies of its disk
would all start with that same address. vm/remote.sh master-refresh therefore runs this with -Install
in the master image: it removes the fixed address from the saved settings, registers a startup task
that runs this script, and shuts the guest down. win11 itself never gets the task.

At each start the task reads the network card's hardware address. Copies get 02:0A:4D:00:00:NN, and NN
(hexadecimal) is the last part of the guest's address, 10.77.0.NN. With any other card it does nothing.
The network is also marked Private, because the guest's SSH firewall rule covers only that profile.
Results go to C:\OEM\guest-address.log.

.PARAMETER Install Set the master image up as described, then shut it down.
#>
param(
    [switch]$Install
)
$ErrorActionPreference = 'Stop'

$TaskName = 'Copy address'
$ScriptPath = 'C:\OEM\guest-address.ps1'
$LogPath = 'C:\OEM\guest-address.log'
$CardPrefix = '02-0A-4D-00-00-'
$Network = '10.77.0.'
$Gateway = '10.77.0.1'
$DnsServers = '1.1.1.1', '9.9.9.9'

<# Run a step until it works or a minute has passed: network services come up during startup. #>
function Invoke-WithRetry([scriptblock]$Step, [int]$Seconds = 60) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ($true) {
        try {
            return & $Step
        }
        catch {
            if ((Get-Date) -ge $deadline) {
                throw
            }
            Start-Sleep -Milliseconds 500
        }
    }
}

<# Set this copy's address, unless an earlier start of the same copy already did. #>
function Set-CopyAddress($Adapter) {
    $index = $Adapter.ifIndex
    $address = $Network + [Convert]::ToInt32($Adapter.MacAddress.Substring($CardPrefix.Length), 16)
    $current = Get-NetIPAddress -InterfaceIndex $index -AddressFamily IPv4 -ErrorAction SilentlyContinue
    if ($current.IPAddress -contains $address) {
        Write-Host "address: $address (already set)"
        return
    }

    Set-NetIPInterface -InterfaceIndex $index -AddressFamily IPv4 -Dhcp Disabled
    $current | Remove-NetIPAddress -Confirm:$false
    Get-NetRoute -InterfaceIndex $index -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
        Remove-NetRoute -Confirm:$false
    New-NetIPAddress -InterfaceIndex $index -IPAddress $address -PrefixLength 24 -DefaultGateway $Gateway | Out-Null
    Set-DnsClientServerAddress -InterfaceIndex $index -ServerAddresses $DnsServers
    Write-Host "address: $address"
}

# ── Setup, in the master image only ──
if ($Install) {
    if ($PSCommandPath -ne $ScriptPath) {
        Copy-Item $PSCommandPath $ScriptPath -Force
    }
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$ScriptPath`""
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    # Priority 4 is normal; the default, 7, runs behind everything else at startup.
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -Priority 4
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null

    $adapter = Get-NetAdapter -Physical | Where-Object Status -eq 'Up' | Select-Object -First 1
    # Every copy has the same computer name; without NetBIOS they do not announce it to each other.
    $config = Get-CimInstance Win32_NetworkAdapterConfiguration -Filter "InterfaceIndex=$($adapter.ifIndex)"
    Invoke-CimMethod -InputObject $config -MethodName SetTcpipNetbios -Arguments @{ TcpipNetbiosOptions = [uint32]2 } | Out-Null

    # Build folders that interrupted builds left in win11 would otherwise be in every copy.
    Remove-Item (Join-Path $env:TEMP 'WindowsAppBuilds\*') -Recurse -Force -ErrorAction SilentlyContinue

    # This may end the SSH session that runs the script; the shutdown still follows.
    Get-NetIPAddress -InterfaceIndex $adapter.ifIndex -AddressFamily IPv4 -PolicyStore PersistentStore |
        Remove-NetIPAddress -Confirm:$false
    Set-NetIPInterface -InterfaceIndex $adapter.ifIndex -AddressFamily IPv4 -Dhcp Enabled -PolicyStore PersistentStore
    & shutdown.exe /s /t 5 | Out-Null
    Write-Output "task '$TaskName' registered, fixed address removed, shutting down"
    return
}

# ── Startup task ──
Start-Transcript $LogPath | Out-Null
try {
    $adapter = Invoke-WithRetry {
        $found = Get-NetAdapter -Physical | Where-Object Status -eq 'Up' | Select-Object -First 1
        if (-not $found) {
            throw 'no network card is up yet'
        }
        $found
    }
    if (-not $adapter.MacAddress.StartsWith($CardPrefix)) {
        Write-Host "network card $($adapter.MacAddress) is not a copy's; nothing to do"
        return
    }
    Invoke-WithRetry { Set-CopyAddress $adapter }

    # Windows names the network a few seconds after the address is set, and may call it Public.
    Invoke-WithRetry {
        $networkProfile = Get-NetConnectionProfile -InterfaceIndex $adapter.ifIndex -ErrorAction Stop
        if ($networkProfile.Name -eq 'Identifying...') {
            throw 'Windows is still identifying the network'
        }
        if ($networkProfile.NetworkCategory -ne 'Private') {
            Set-NetConnectionProfile -InterfaceIndex $adapter.ifIndex -NetworkCategory Private
        }
        Write-Host "network: $($networkProfile.Name), private"
    }
}
finally {
    Stop-Transcript | Out-Null
}
