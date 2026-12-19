# Kids Guard: USB filter driver for the iPhone, so the probe can pair it with no Apple software.
# Adapted from github.com/0xaander/iphone-usb-reverse-tethering-windows (MIT).
#   install : libusb-win32 filter (Microsoft-signed catalog) on the iPhone composite device only,
#             Apple's lower filter detached (it forces USB configuration 1), configuration 2 (PTP + usbmux).
#   remove  : undoes all of it and restarts the iPhone device.
#   status  : lists the iPhone's USB devices and drivers (no changes, no admin).
param([string]$Action = 'status', [string]$Tools = '', [string]$Log = '', [string]$App = '')
$ErrorActionPreference = 'Stop'
$out = New-Object System.Collections.Generic.List[string]
function Say($m) { $out.Add($m); Write-Host $m }
$Arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'arm64' } else { 'amd64' }
$PhoneRe = '^USB\\VID_05AC&PID_12[9AB][0-9A-F]\\[^&]+$'

function Phone { Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match $PhoneRe } | Select-Object -First 1 }

try {
    if ($Action -eq 'status') {
        $all = Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match 'VID_05AC' }
        if (-not $all) { Say 'No Apple USB device present.' }
        foreach ($d in $all) {
            $svc = (Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName DEVPKEY_Device_Service -ErrorAction SilentlyContinue).Data
            $inf = (Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName DEVPKEY_Device_DriverInfPath -ErrorAction SilentlyContinue).Data
            Say ("{0,-6} {1,-14} {2} | service={3} inf={4} | {5}" -f $d.Status, $d.Class, $d.FriendlyName, $svc, $inf, $d.InstanceId)
        }
        $p = Phone
        if ($p) {
            $k = Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Enum\$($p.InstanceId)"
            Say "iPhone filters: upper=[$($k.UpperFilters -join ',')] lower=[$($k.LowerFilters -join ',')]"
            $dp = Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Enum\$($p.InstanceId)\Device Parameters" -ErrorAction SilentlyContinue
            Say "config value: $($dp.OriginalConfigurationValue)"
        }
        Say "libusb0 service: $((Get-Service libusb0 -ErrorAction SilentlyContinue).Status)"
    }
    elseif ($Action -eq 'install') {
        $exe = Join-Path $Tools "bin\$Arch\install-filter.exe"
        $sig = Get-AuthenticodeSignature (Join-Path $Tools 'bin\libusb0.cat')
        if ($sig.Status -ne 'Valid') { throw "libusb0.cat signature not valid: $($sig.Status)" }
        Say "driver catalog signed by: $($sig.SignerCertificate.Subject.Split(',')[0])"
        $p = Phone
        if (-not $p) { throw 'No iPhone on USB. Plug it in with a data cable, unlock it, and try again.' }
        $id = $p.InstanceId
        $hw = ($id -split '\\')[0..1] -join '\'
        Say "iPhone: $($p.FriendlyName) $id"
        $enumKey = "HKLM:\SYSTEM\CurrentControlSet\Enum\$id"
        if (-not ((Get-ItemProperty $enumKey).UpperFilters -contains 'libusb0')) {
            & $exe install "--device=$hw" | Out-Null
        }
        $sysDst = "$env:SystemRoot\System32\drivers\libusb0.sys"
        if (-not (Test-Path $sysDst) -or (Get-Service libusb0 -ErrorAction SilentlyContinue).Status -ne 'Running') {
            Copy-Item (Join-Path $Tools "bin\$Arch\libusb0.sys") $sysDst -Force
            try { Start-Service libusb0 -ErrorAction Stop } catch { }
        }
        Say "filter installed, service $((Get-Service libusb0).Status)"
        $lf = (Get-ItemProperty $enumKey).LowerFilters
        if ($lf -contains 'AppleLowerFilter') {
            $rest = @($lf | Where-Object { $_ -ne 'AppleLowerFilter' })
            if ($rest.Count) { Set-ItemProperty $enumKey LowerFilters ([string[]]$rest) -Type MultiString } else { Remove-ItemProperty $enumKey LowerFilters }
            Say 'AppleLowerFilter detached'
        }
        $hk = "$enumKey\Device Parameters"
        Set-ItemProperty $hk OriginalConfigurationValue 2 -Type DWord
        Set-ItemProperty $hk AltConfigurationValue 0 -Type DWord
        Say 'USB configuration 2 (PTP + usbmux)'
        pnputil /restart-device "$id" | Out-Null
        $t = 0; while ($t -lt 25 -and (Get-PnpDevice -InstanceId $id).Status -ne 'OK') { Start-Sleep 1; $t++ }
        Say "device restarted: $((Get-PnpDevice -InstanceId $id).Status)"
        if ($App -and (Test-Path $App)) {
            # finding the phone on Wi-Fi (Bonjour) needs inbound replies: allow it now, so Windows never asks
            Remove-NetFirewallRule -DisplayName 'Kids Guard' -ErrorAction SilentlyContinue
            New-NetFirewallRule -DisplayName 'Kids Guard' -Direction Inbound -Program $App -Action Allow -Profile Private,Domain | Out-Null
            Say "firewall: Kids Guard allowed on home networks"
        }
    }
    elseif ($Action -eq 'remove') {
        Get-ChildItem 'HKLM:\SYSTEM\CurrentControlSet\Enum\USB' | Where-Object { $_.PSChildName -match '^VID_05AC&PID_12[9AB][0-9A-F]$' } | ForEach-Object {
            Get-ChildItem $_.PSPath | ForEach-Object {
                $k = $_.PSPath; $p = Get-ItemProperty $k
                if ($p.UpperFilters -contains 'libusb0') {
                    $rest = @($p.UpperFilters | Where-Object { $_ -ne 'libusb0' })
                    if ($rest.Count) { Set-ItemProperty $k UpperFilters ([string[]]$rest) -Type MultiString } else { Remove-ItemProperty $k UpperFilters }
                    Say "libusb0 filter removed: $($_.PSChildName)"
                }
                if (-not ($p.LowerFilters -contains 'AppleLowerFilter') -and (Get-Service AppleLowerFilter -ErrorAction SilentlyContinue)) {
                    Set-ItemProperty $k LowerFilters ([string[]]@('AppleLowerFilter')) -Type MultiString; Say "AppleLowerFilter restored: $($_.PSChildName)"
                }
                $dp = Join-Path $k 'Device Parameters'
                if (Test-Path $dp) { Set-ItemProperty $dp OriginalConfigurationValue 0 -Type DWord; Set-ItemProperty $dp AltConfigurationValue 0 -Type DWord }
            }
        }
        $exe = Join-Path $Tools "bin\$Arch\install-filter.exe"
        if (Test-Path $exe) { & $exe uninstall --all-devices | Out-Null }
        Stop-Service libusb0 -Force -ErrorAction SilentlyContinue
        sc.exe delete libusb0 | Out-Null
        Remove-Item "$env:SystemRoot\System32\drivers\libusb0.sys" -Force -ErrorAction SilentlyContinue
        Say 'libusb0 service and driver removed'
        Remove-NetFirewallRule -DisplayName 'Kids Guard' -ErrorAction SilentlyContinue
        $p = Phone
        if ($p) { pnputil /restart-device "$($p.InstanceId)" | Out-Null; Say "restarted $($p.InstanceId)" }
    }
    Say 'DONE'
}
catch { Say "FAILED: $($_.Exception.Message)" }
if ($Log) { $out | Set-Content -Path $Log -Encoding UTF8 }
