param([string]$TargetPath)
$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$LauncherExe = Join-Path $ProjectRoot 'Monitor.exe'
$ScriptPath = Join-Path $ProjectRoot 'Monitor.ps1'
if (-not (Test-Path -LiteralPath $ScriptPath)) { throw "Monitor GUI script was not found: $ScriptPath" }

$DesktopPath = [Environment]::GetFolderPath('Desktop')
$ShortcutPath = Join-Path $DesktopPath 'Monitor.lnk'
$Shell = New-Object -ComObject WScript.Shell
$Shortcut = $Shell.CreateShortcut($ShortcutPath)
$Shortcut.WorkingDirectory = $ProjectRoot
$Shortcut.Description = 'MonitorLink display control panel'
$IconPath = Join-Path $ProjectRoot 'Monitor.ico'
if (Test-Path -LiteralPath $IconPath) { $Shortcut.IconLocation = "$IconPath,0" }

if (-not $TargetPath -and (Test-Path -LiteralPath $LauncherExe)) {
    $Shortcut.TargetPath = $LauncherExe
    $Shortcut.Arguments = ''
    $Shortcut.WindowStyle = 1
} else {
    if (-not $TargetPath) { $TargetPath = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe' }
    if (-not (Test-Path -LiteralPath $TargetPath)) { throw "PowerShell was not found: $TargetPath" }
    $Shortcut.TargetPath = $TargetPath
    $Shortcut.Arguments = "-NoProfile -STA -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$ScriptPath`""
    $Shortcut.WindowStyle = 7
}
$Shortcut.Save()
Write-Output $ShortcutPath
