@echo off
rem Baut aus entropia_tracker.py eine einzelne "Entropia Tracker from Pax.exe" zum Weitergeben.
rem Deine eigenen Daten (Sessions, Inventar, Einstellungen) kommen NICHT in die .exe.
cd /d "%~dp0"
set PY=
where py >nul 2>nul && set PY=py
if "%PY%"=="" where python >nul 2>nul && set PY=python
if "%PY%"=="" (
  echo Python wurde nicht gefunden.
  pause
  exit /b 1
)
echo [1/3] PyInstaller installieren/aktualisieren ...
%PY% -m pip install --upgrade --user pyinstaller
if errorlevel 1 (
  echo Installation von PyInstaller fehlgeschlagen.
  pause
  exit /b 1
)
echo [2/3] Sauberen Bau-Ordner anlegen ...
if exist build_tmp rmdir /s /q build_tmp
mkdir build_tmp
copy /y entropia_tracker.py build_tmp\entropia_tracker.py >nul
cd build_tmp
echo [3/3] "Entropia Tracker from Pax.exe" bauen (dauert 1-2 Minuten) ...
%PY% -m PyInstaller --noconfirm --onefile --windowed --name "Entropia Tracker from Pax" entropia_tracker.py
if errorlevel 1 (
  echo Bau fehlgeschlagen.
  pause
  exit /b 1
)
cd ..
if not exist "Weitergeben" mkdir "Weitergeben"
copy /y "build_tmp\dist\Entropia Tracker from Pax.exe" "Weitergeben\Entropia Tracker from Pax.exe" >nul
rmdir /s /q build_tmp
echo.
echo Fertig: Ordner "Weitergeben\Entropia Tracker from Pax.exe"
echo Die .exe kann einzeln verschickt werden. Beim ersten Start legt sie ihre Daten neben sich an.
pause
