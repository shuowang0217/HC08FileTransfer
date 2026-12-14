$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$python = '.\.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Run setup.ps1 first or use build.bat.'
}
function Run-Python {
    & $python @args
    if ($LASTEXITCODE -ne 0) { throw "Python command failed ($LASTEXITCODE): $args" }
}
Run-Python -m pip install -r requirements.txt
Run-Python -m pytest -q
Run-Python -m PyInstaller --noconfirm --clean HC08FileTransfer.spec
Write-Host 'Build complete: dist\HC08FileTransfer\HC08FileTransfer.exe'
