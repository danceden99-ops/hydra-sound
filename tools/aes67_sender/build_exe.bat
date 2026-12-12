@echo off
rem Builds HydraAES67Sender.exe (needs Python 3.10+ for Windows: https://www.python.org/downloads/)
cd /d "%~dp0"
python -m pip install --upgrade pyinstaller || goto :err
python -m PyInstaller --onefile --windowed --clean --name HydraAES67Sender aes67_sender.py || goto :err
echo.
echo Done: %~dp0dist\HydraAES67Sender.exe
pause
exit /b 0
:err
echo Build failed.
pause
exit /b 1
