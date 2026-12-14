@echo off
setlocal
cd /d "%~dp0"
set "PY=.venv\Scripts\python.exe"
if exist "%PY%" goto install
where py >nul 2>&1
if errorlevel 1 goto pathpython
py -3.12 -m venv .venv 2>nul
if exist "%PY%" goto install
py -3.11 -m venv .venv 2>nul
if exist "%PY%" goto install
py -3.14 -m venv .venv 2>nul
if exist "%PY%" goto install
:pathpython
python -c "import sys,struct; assert sys.platform=='win32' and sys.version_info >= (3,10) and struct.calcsize('P')==8" || goto failed
python -m venv .venv || goto failed
:install
"%PY%" -c "import sys,struct; assert sys.platform=='win32' and sys.version_info >= (3,10) and struct.calcsize('P')==8" || goto failed
"%PY%" -m pip install -r requirements.txt || goto failed
"%PY%" -m pytest -q || goto failed
"%PY%" -m PyInstaller --noconfirm --clean HC08FileTransfer.spec || goto failed
if not exist "dist\HC08FileTransfer\HC08FileTransfer.exe" goto failed
echo Build complete: dist\HC08FileTransfer\HC08FileTransfer.exe
pause
exit /b 0
:failed
echo Build failed. Install Windows CPython 3.12 x64 and check the error above.
pause
exit /b 1
