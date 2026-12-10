@echo off
setlocal
rem Windows-native CLI launcher (no WSL). Usage: meeting.cmd status
if "%MEETING_HOME%"=="" set "MEETING_HOME=D:\MTA\Project_n_Product\meeting-e2e-data"
cd /d "%~dp0..\.."
if not exist ".venv-win\Scripts\meeting.exe" call "%~dp0setup.cmd"
".venv-win\Scripts\meeting.exe" %*
endlocal
