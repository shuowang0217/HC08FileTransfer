$ErrorActionPreference = "Stop"

function Find-CompatiblePython {
    $candidates = @(
        "$env:LOCALAPPDATA\Python\pythoncore-3.14-64\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python314\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
        "C:\Program Files\Python312\python.exe",
        "C:\Program Files\Python311\python.exe"
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    $launcher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($launcher) {
        foreach ($minor in @("3.14", "3.12", "3.11")) {
            & $launcher.Source "-$minor" -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0) {
                return (& $launcher.Source "-$minor" -c "import sys; print(sys.executable)").Trim()
            }
        }
    }
    return $null
}

$python = Find-CompatiblePython
if (-not $python) {
    Write-Host "Compatible Windows CPython 3.11/3.12/3.14 was not found." -ForegroundColor Red
    Write-Host "MSYS2 Python cannot install the PySide6 Windows desktop package."
    Write-Host "Install Python 3.12 64-bit from https://www.python.org/downloads/windows/"
    Write-Host "Select 'Add python.exe to PATH', then run .\setup.ps1 again."
    exit 1
}

Write-Host "Using Python: $python"
if (-not (Test-Path -LiteralPath ".venv\Scripts\python.exe")) {
    & $python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "Virtual environment creation failed." }
}
$venvPython = ".\.venv\Scripts\python.exe"
& $venvPython -c "import sys,struct; assert sys.platform=='win32' and sys.version_info >= (3,10) and struct.calcsize('P')==8"
if ($LASTEXITCODE -ne 0) { throw "Invalid virtual environment. Rename .venv and retry." }
& $venvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw "pip upgrade failed." }
& $venvPython -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed." }
& $venvPython -m pytest -q
if ($LASTEXITCODE -ne 0) { throw "Tests failed." }

Write-Host "Setup and tests completed. Run: .\run.ps1" -ForegroundColor Green
