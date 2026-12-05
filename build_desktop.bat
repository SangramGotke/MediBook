@echo off
cd /d "%~dp0"
python -m pip show pyinstaller >nul 2>nul
if errorlevel 1 (
    echo Installing PyInstaller for standalone desktop executable build...
    python -m pip install pyinstaller
)
python -m PyInstaller --noconfirm --clean MediBook.spec
if %errorlevel%==0 (
    echo Build complete! Standalone desktop app is at dist\MediBook\MediBook.exe
)
pause
