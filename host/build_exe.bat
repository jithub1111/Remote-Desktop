@echo off
rem Builds dist\RemoteDesktopHost.exe (single file, includes the web client).
cd /d "%~dp0"
if not exist .venv (
  py -3 -m venv .venv || python -m venv .venv
)
.venv\Scripts\python -m pip install -r requirements.txt pyinstaller
.venv\Scripts\pyinstaller --noconfirm --onefile --windowed --icon icon.ico --name RemoteDesktopHost --collect-submodules dxcam --collect-data soundcard --add-data "..\client;client" server.py
echo.
echo Built: %~dp0dist\RemoteDesktopHost.exe
