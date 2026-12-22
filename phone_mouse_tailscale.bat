@echo off
rem Phone Mouse via Tailscale: comme phone_mouse.bat, mais le lien et le QR code utilisent l'adresse Tailscale du PC
rem (telephone hors du Wi-Fi local). Tailscale doit etre connecte sur le PC et sur le telephone.
rem Installe ce qui manque puis lance le serveur. Garde cette fenetre ouverte pendant l'utilisation.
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
%PY% phone_mouse.py --tailscale
pause
