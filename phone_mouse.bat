@echo off
rem Phone Mouse: installe ce qui manque puis lance le serveur. Garde cette fenetre ouverte pendant l'utilisation.
cd /d "%~dp0"
set "PY=python"
where py >nul 2>nul && set "PY=py -3"
%PY% -m pip install --quiet --disable-pip-version-check aiohttp pynput cryptography qrcode
if errorlevel 1 (
  echo.
  echo Python est introuvable ou l'installation des modules a echoue.
  echo Installe Python depuis https://www.python.org/downloads/ puis relance ce fichier.
  pause
  exit /b 1
)
%PY% phone_mouse.py
pause
