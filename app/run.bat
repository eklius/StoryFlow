@echo off
REM StoryFlow - pass all arguments to the CLI.
REM Usage: run.bat status demo
REM        run.bat all demo --dry-run
setlocal
cd /d "%~dp0"
if exist "config\set_keys.bat" call "config\set_keys.bat"
py -m silver_radio %*
endlocal
