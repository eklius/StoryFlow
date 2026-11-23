@echo off
REM StoryFlow git push helper - double click to run.
REM Push master to GitHub and verify. See git/gitpush.md for details.
cd /d "%~dp0.."
py "%~dp0push.py" %*
if errorlevel 1 pause
