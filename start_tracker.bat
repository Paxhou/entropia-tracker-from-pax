@echo off
cd /d "%~dp0"
echo Starte Entropia Tracker...
where py >nul 2>nul
if %errorlevel%==0 (
  py entropia_tracker.py
  goto ende
)
where python >nul 2>nul
if %errorlevel%==0 (
  python entropia_tracker.py
  goto ende
)
echo.
echo Python wurde nicht gefunden!
echo Bitte von python.org installieren und den Haken bei "Add python.exe to PATH" setzen.
:ende
pause
