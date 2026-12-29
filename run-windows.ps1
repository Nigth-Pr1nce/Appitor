$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvDir = Join-Path $ProjectRoot '.venv'
$PythonExe = Join-Path $VenvDir 'Scripts\python.exe'

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    throw 'Python 3 is required. Install it from python.org or Microsoft Store, then rerun this script.'
}
if (-not (Test-Path $PythonExe)) {
    python -m venv $VenvDir
}
& $PythonExe -m pip install -r (Join-Path $ProjectRoot 'host\requirements.txt')
& $PythonExe -u (Join-Path $ProjectRoot 'host\server.py')
