@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv-desktop\Scripts\python.exe" (
  python -m venv .venv-desktop
)
call .venv-desktop\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements-desktop.txt
pyinstaller --noconfirm --clean Doulv.spec

echo.
echo Build finished: dist\Doulv.exe
pause
