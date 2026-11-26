@echo off
chcp 65001 > nul
title Painel de Gestao de Candidaturas
echo =====================================================================
echo   Iniciando Web App de Gestao de Candidaturas (SQLite Local)
echo   URL: http://127.0.0.1:8765
echo =====================================================================

rem Encerra qualquer servidor antigo que ainda esteja ocupando a porta 8765
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:":8765 .*LISTENING"') do (
  echo Encerrando servidor anterior - PID %%p
  taskkill /PID %%p /F > nul 2>&1
)
timeout /t 1 /nobreak > nul

start "" http://127.0.0.1:8765
set PYTHONUTF8=1
python "%~dp0webapp_gestao\app.py"
pause
