@echo off
setlocal
rem Windows-native test runner. Usage: test.cmd [pytest args...]
cd /d "%~dp0..\.."
if not exist ".venv-win\Scripts\python.exe" call "%~dp0setup.cmd"
".venv-win\Scripts\python.exe" -m pytest -q %*
endlocal
