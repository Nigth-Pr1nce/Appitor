$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot
$VenvDir = Join-Path $ProjectRoot '.venv'
$PythonExe = Join-Path $VenvDir 'Scripts\python.exe'
$PyInstallerExe = Join-Path $VenvDir 'Scripts\pyinstaller.exe'

# Stop running Monitor panel/server/iproxy instances so dist\MonitorLink is unlocked.
try {
    Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -match 'Monitor\.ps1'
    } | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
} catch { }
foreach ($name in @('MonitorLink', 'iproxy', 'Monitor')) {
    Get-Process -Name $name -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Milliseconds 600

# Ensure Python virtual environment and build dependencies exist before packaging.
if (-not (Test-Path $PythonExe)) {
    if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
        throw 'Python 3 is required. Install it from python.org or Microsoft Store, then rerun this script.'
    }
    python -m venv $VenvDir
}
& $PythonExe -m pip install -r (Join-Path $ProjectRoot 'host\build-requirements.txt')
if ($LASTEXITCODE -ne 0) {
    throw "pip install failed with exit code $LASTEXITCODE"
}

# Repackage native iPad Swift Playgrounds app archive.
$SwiftDir = Join-Path $ProjectRoot 'ipad-native\MonitorLink.swiftpm'
$SwiftZip = Join-Path $ProjectRoot 'ipad-native\MonitorLink-iPad.swiftpm.zip'
$DownloadSwiftZip = Join-Path $ProjectRoot 'MonitorLink-Download\MonitorLink-iPad.swiftpm.zip'
if (Test-Path -LiteralPath $SwiftDir) {
    if (Test-Path -LiteralPath $SwiftZip) { Remove-Item -LiteralPath $SwiftZip -Force }
    & $PythonExe -c "import zipfile; from pathlib import Path; src=Path('ipad-native/MonitorLink.swiftpm'); zf=zipfile.ZipFile('ipad-native/MonitorLink-iPad.swiftpm.zip','w',zipfile.ZIP_DEFLATED);
with zf:
    [zf.write(p, p.relative_to(src.parent).as_posix()) for p in sorted(src.rglob('*')) if p.is_file()]"
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to repackage $SwiftZip"
    }
    if (Test-Path -LiteralPath (Split-Path -Parent $DownloadSwiftZip)) {
        Copy-Item -LiteralPath $SwiftZip -Destination $DownloadSwiftZip -Force
    }
    Write-Host "Repackaged $SwiftZip (POSIX paths)"
}

# Build true GUI-subsystem console-free Monitor.exe launcher.
$CscExe = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$LauncherSource = Join-Path $ProjectRoot 'MonitorLauncher.cs'
$LauncherExe = Join-Path $ProjectRoot 'Monitor.exe'
$IconFile = Join-Path $ProjectRoot 'Monitor.ico'
if ((Test-Path -LiteralPath $CscExe) -and (Test-Path -LiteralPath $LauncherSource)) {
    $cscArgs = @('/nologo', '/optimize+', '/codepage:65001', '/target:winexe', "/out:$LauncherExe")
    if (Test-Path -LiteralPath $IconFile) { $cscArgs += "/win32icon:$IconFile" }
    $cscArgs += $LauncherSource
    & $CscExe @cscArgs
    if ($LASTEXITCODE -ne 0) {
        throw "csc.exe failed with exit code $LASTEXITCODE"
    }
    Write-Host "Built console-free launcher $LauncherExe"
}

# Build MonitorLink.exe without a console window.
& $PyInstallerExe --clean --noconfirm --onedir --noconsole --icon "$IconFile" --name MonitorLink --add-data "ipad;ipad" --add-data "vendor\iproxy;libimobiledevice-windows" --add-data "ipad-native\MonitorLink-iPad.swiftpm.zip;downloads" --collect-all aiortc --collect-all av --collect-all pylibsrtp --collect-all dxcam (Join-Path $ProjectRoot 'host\server.py')
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}

$PackageItems = @(
    (Join-Path $ProjectRoot 'dist\MonitorLink'),
    (Join-Path $ProjectRoot 'Monitor.ps1'),
    (Join-Path $ProjectRoot 'start-windows.bat'),
    (Join-Path $ProjectRoot 'Monitor.bat'),
    (Join-Path $ProjectRoot 'Monitor.ico'),
    (Join-Path $ProjectRoot 'create-monitor-shortcut.ps1'),
    (Join-Path $ProjectRoot 'install-vdd-driver.bat'),
    (Join-Path $ProjectRoot 'install-vdd-driver.ps1'),
    (Join-Path $ProjectRoot 'README.md')
)
if (Test-Path -LiteralPath $LauncherExe) { $PackageItems += $LauncherExe }

$PackagePath = Join-Path $ProjectRoot 'MonitorLink-Windows.zip'
Compress-Archive -Force -Path $PackageItems -DestinationPath $PackagePath
$DownloadPackagePath = Join-Path $ProjectRoot 'MonitorLink-Download\MonitorLink-Windows.zip'
if (Test-Path -LiteralPath (Split-Path -Parent $DownloadPackagePath)) {
    Copy-Item -LiteralPath $PackagePath -Destination $DownloadPackagePath -Force
}
& (Join-Path $ProjectRoot 'create-monitor-shortcut.ps1')
Write-Host "Created $PackagePath"
