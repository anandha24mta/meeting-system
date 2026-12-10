@echo off
setlocal
rem Windows-native E2E runner (real Gemini, uses persistent data home).
rem Usage: e2e.cmd
if "%MEETING_HOME%"=="" set "MEETING_HOME=D:\MTA\Project_n_Product\meeting-e2e-data"
cd /d "%~dp0..\.."
if not exist ".venv-win\Scripts\python.exe" call "%~dp0setup.cmd"
".venv-win\Scripts\python.exe" "%MEETING_HOME%\e2e_run.py" %*
endlocal
