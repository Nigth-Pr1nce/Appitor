param(
    [Parameter(Mandatory = $true)]
    [string]$IproxyPath,
    [string]$Udid,
    [ValidateRange(1, 65535)]
    [int]$DevicePort = 8766
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path -LiteralPath $IproxyPath -PathType Leaf)) {
    throw "iproxy.exe not found: $IproxyPath"
}

$service = Get-Service -Name AppleMobileDeviceService -ErrorAction SilentlyContinue
if (-not $service) {
    throw 'Apple Mobile Device Support is missing. Install Apple Devices or iTunes for Windows, connect the iPad by USB-C, and tap Trust This Computer. No changes were made.'
}
if ($service.Status -ne 'Running') {
    Start-Service -Name AppleMobileDeviceService
}

$arguments = @()
if ($Udid) {
    $arguments += @('-u', $Udid)
}
$arguments += "${DevicePort}:${DevicePort}"

Write-Host "Forwarding Windows 127.0.0.1:$DevicePort to iPad TCP port $DevicePort."
Write-Host 'Keep this window open. The native MonitorLink iPad app must be running and listening on that port.'
& $IproxyPath @arguments
if ($LASTEXITCODE -ne 0) {
    throw "iproxy exited with code $LASTEXITCODE"
}
