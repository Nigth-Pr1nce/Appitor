param([string]$PackagePath)

$ErrorActionPreference = 'Stop'
$WingetId = 'VirtualDrivers.Virtual-Display-Driver'
$PackagesRoot = Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages'
$SettingsDirectory = 'C:\VirtualDisplayDriver'
$SettingsPath = Join-Path $SettingsDirectory 'vdd_settings.xml'

function Find-VddPackage {
    Get-ChildItem -LiteralPath $PackagesRoot -Directory -Filter 'VirtualDrivers.Virtual-Display-Driver_*' -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1
}

function Set-IpadDriverSettings([string]$XmlPath) {
    [xml]$Config = Get-Content -LiteralPath $XmlPath -Raw
    $Resolutions = $Config.vdd_settings.resolutions
    if (-not $Resolutions) { throw 'The VDD settings file has no resolutions section.' }
    $Count = $Config.SelectSingleNode('/vdd_settings/monitors/count')
    if (-not $Count) { throw 'The VDD settings file has no monitor count.' }
    $Changed = $Count.InnerText -ne '1'
    $Count.InnerText = '1'

    $NativeModes = @(@{ Width = 2360; Height = 1640 }, @{ Width = 2732; Height = 2048 }, @{ Width = 2224; Height = 1668 }, @{ Width = 2048; Height = 1536 })
    $Modes = foreach ($Mode in $NativeModes) {
        foreach ($Scale in @(1, 1.25, 1.5, 2)) {
            @{ Width = 2 * [Math]::Round($Mode.Width / $Scale / 2); Height = 2 * [Math]::Round($Mode.Height / $Scale / 2) }
        }
    }
    $Existing = @($Resolutions.resolution | ForEach-Object { "$( $_.width )x$( $_.height )" })
    foreach ($Mode in $Modes) {
        $Key = "$($Mode.Width)x$($Mode.Height)"
        if ($Existing -contains $Key) { continue }
        $Node = $Config.CreateElement('resolution')
        foreach ($Value in @(@('width', $Mode.Width), @('height', $Mode.Height), @('refresh_rate', 60))) {
            $Child = $Config.CreateElement($Value[0])
            $Child.InnerText = [string]$Value[1]
            [void]$Node.AppendChild($Child)
        }
        [void]$Resolutions.InsertBefore($Node, $Resolutions.FirstChild)
        $Existing += $Key
        $Changed = $true
    }
    if ($Changed) {
        $BackupPath = "$XmlPath.$(Get-Date -Format 'yyyyMMdd-HHmmss-fff').bak"
        $WriterSettings = New-Object System.Xml.XmlWriterSettings
        $WriterSettings.Encoding = New-Object System.Text.UTF8Encoding($false)
        $WriterSettings.Indent = $true
        $Writer = [System.Xml.XmlWriter]::Create("$XmlPath.monitorlink.tmp", $WriterSettings)
        try { $Config.Save($Writer) } finally { $Writer.Dispose() }
        [System.IO.File]::Replace("$XmlPath.monitorlink.tmp", $XmlPath, $BackupPath)
        Write-Host "Configured one monitor and the iPad display modes. Backup: $BackupPath"
    }
}

function Get-VddRootDevices {
    Get-PnpDevice -Class Display -PresentOnly | Where-Object {
        $_.InstanceId -like 'ROOT\DISPLAY\*' -and
        (Get-PnpDeviceProperty -InstanceId $_.InstanceId -KeyName 'DEVPKEY_Device_HardwareIds').Data -contains 'Root\MttVDD'
    }
}

function Install-VddDriver([string]$PackageRoot) {
    # The package directory names the AMD64 build "x86"; the INF itself targets NTamd64.
    $DriverDirectory = Join-Path $PackageRoot 'SignedDrivers\x86\VDD'
    $InfPath = Join-Path $DriverDirectory 'MttVDD.inf'
    $CatalogPath = Join-Path $DriverDirectory 'mttvdd.cat'
    foreach ($File in @($InfPath, $CatalogPath)) {
        if (-not (Test-Path -LiteralPath $File)) { throw "Required signed driver file is missing: $File" }
    }

    $CatalogSignature = Get-AuthenticodeSignature -LiteralPath $CatalogPath
    if ($CatalogSignature.Status -ne 'Valid') { throw "Driver catalog signature is not valid: $($CatalogSignature.Status)" }

    New-Item -ItemType Directory -Path $SettingsDirectory -Force | Out-Null
    if (-not (Test-Path -LiteralPath $SettingsPath)) {
        $DefaultSettings = Join-Path $PackageRoot 'Dependencies\vdd_settings.xml'
        if (-not (Test-Path -LiteralPath $DefaultSettings)) { throw "Default VDD settings are missing: $DefaultSettings" }
        Copy-Item -LiteralPath $DefaultSettings -Destination $SettingsPath
    }
    Set-IpadDriverSettings $SettingsPath

    # Install the driver package, then leave every VDD instance disabled at rest.
    & "$env:WINDIR\System32\pnputil.exe" /add-driver $InfPath | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "PnPUtil failed to stage the VDD driver (exit code $LASTEXITCODE)." }

    $RootDisplays = @(Get-VddRootDevices)
    if ($RootDisplays.Count -eq 0) {
        $DevconPath = Join-Path $PackageRoot 'Dependencies\devcon.exe'
        $DevconSignature = Get-AuthenticodeSignature -LiteralPath $DevconPath
        if ($DevconSignature.Status -ne 'Valid') { throw "DevCon signature is not valid: $($DevconSignature.Status)" }
        & $DevconPath install $InfPath 'Root\MttVDD' | Out-Host
        if ($LASTEXITCODE -ne 0) { throw "DevCon failed with exit code $LASTEXITCODE." }
        $RootDisplays = @(Get-VddRootDevices)
        if ($RootDisplays.Count -eq 0) { throw 'Windows did not enumerate the VDD device.' }
    }
    foreach ($Device in $RootDisplays) {
        $Problem = (Get-PnpDeviceProperty -InstanceId $Device.InstanceId -KeyName 'DEVPKEY_Device_ProblemCode').Data
        if ($Problem -eq 22) { continue } # CM_PROB_DISABLED
        Disable-PnpDevice -InstanceId $Device.InstanceId -Confirm:$false
        $Problem = (Get-PnpDeviceProperty -InstanceId $Device.InstanceId -KeyName 'DEVPKEY_Device_ProblemCode').Data
        if ($Problem -ne 22) { throw "Windows has not disabled $($Device.InstanceId). Restart Windows and rerun setup." }
        Write-Host "Disabled automatic startup for VDD device $($Device.InstanceId)."
    }
}

$PackageRoot = $PackagePath
if (-not $PackageRoot) {
    $Package = Find-VddPackage
    if (-not $Package) {
        $Winget = Get-Command winget.exe -ErrorAction SilentlyContinue
        if (-not $Winget) { throw 'WinGet was not found. Install the signed driver from https://github.com/VirtualDrivers/Virtual-Display-Driver/releases' }
        & $Winget.Source install --id $WingetId -e --source winget --accept-source-agreements --accept-package-agreements
        if ($LASTEXITCODE -ne 0) { throw "WinGet failed with exit code $LASTEXITCODE" }
        $Package = Find-VddPackage
    }
    if (-not $Package) { throw 'The Virtual Display Driver package was not found after installation.' }
    $PackageRoot = $Package.FullName
}
if (-not (Test-Path -LiteralPath $PackageRoot)) { throw "Driver package path was not found: $PackageRoot" }

$Principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $Principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    $ErrorLog = Join-Path $env:ProgramData 'MonitorLink-vdd-install.log'
    $ScriptLiteral = $PSCommandPath.Replace("'", "''")
    $PackageLiteral = $PackageRoot.Replace("'", "''")
    $ElevatedCommand = "& '$ScriptLiteral' -PackagePath '$PackageLiteral'"
    $EncodedCommand = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($ElevatedCommand))
    $Arguments = "-NoProfile -ExecutionPolicy Bypass -EncodedCommand $EncodedCommand"
    try {
        Remove-Item -LiteralPath $ErrorLog -Force -ErrorAction SilentlyContinue
        $Elevated = Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList $Arguments -Wait -PassThru
    } catch {
        Write-Error 'Administrator approval was cancelled or could not be started.'
        exit 1
    }
    if ($Elevated.ExitCode -ne 0) {
        if (Test-Path -LiteralPath $ErrorLog) { Get-Content -LiteralPath $ErrorLog | Write-Host }
        Write-Error ("Elevated driver setup failed with exit code " + $Elevated.ExitCode + ".")
        exit $Elevated.ExitCode
    }
    Write-Host 'Virtual display driver setup completed.'
} else {
    try {
        Install-VddDriver $PackageRoot
    } catch {
        $_ | Out-String | Set-Content -LiteralPath (Join-Path $env:ProgramData 'MonitorLink-vdd-install.log')
        throw
    }
}
