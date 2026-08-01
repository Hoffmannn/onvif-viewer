@echo off
cd /d "%~dp0"
echo Instalando dependencias Python (se necessario)...
python -m pip install -r requirements.txt -q
if errorlevel 1 (
  echo Falha ao instalar dependencias.
  pause
  exit /b 1
)
echo.
echo Iniciando monitor 2x2 (RTSP via FFmpeg)...
python viewer.py
exit /b %ERRORLEVEL%
