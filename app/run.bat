@echo off
REM StoryFlow - pass all arguments to the CLI.
REM Usage: run.bat status demo
REM        run.bat init demo --voice 1 --profile realist-elder-family
setlocal
cd /d "%~dp0"
if exist "config\set_keys.bat" call "config\set_keys.bat"
py -m silver_radio %*
set "RC=%errorlevel%"
endlocal & exit /b %RC%
