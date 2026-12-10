@echo off
setlocal
rem One-time Windows-native setup: creates .venv-win and installs the package.
rem Run from anywhere: tools\windows\setup.cmd
cd /d "%~dp0..\.."
if not exist ".venv-win\Scripts\python.exe" (
    echo [setup] creating .venv-win with py launcher...
    py -m venv .venv-win || python -m venv .venv-win
)
echo [setup] upgrading pip...
".venv-win\Scripts\python.exe" -m pip install --upgrade pip
echo [setup] installing meeting-transcriber + pytest...
".venv-win\Scripts\python.exe" -m pip install -e . pytest
where ffmpeg >nul 2>&1 || echo [setup] WARNING: ffmpeg not found. Install: winget install ffmpeg
echo [setup] done. Try: tools\windows\meeting.cmd --help
endlocal
