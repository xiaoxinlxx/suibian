@echo off
chcp 65001 >nul
setlocal EnableExtensions

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
set "PY=%ROOT%\.venv\Scripts\python.exe"
set "SRV=%ROOT%\web\server.py"
set "PORT=8765"

if not exist "%PY%" goto :no_py
if not exist "%SRV%" goto :no_srv

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%ROOT%"

echo [Remote Web Console] Starting on 0.0.0.0:%PORT% (Private + Tailscale + Token)...
echo.
"%PY%" "%SRV%" --host 0.0.0.0 --port %PORT% --allow-private
echo.
echo [Exit code %errorlevel%] Press any key to close...
pause
goto :eof

:no_py
echo [ERROR] Python venv not found: %PY%
pause
exit /b 1

:no_srv
echo [ERROR] Server script not found: %SRV%
pause
exit /b 1
