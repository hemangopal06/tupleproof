@echo off
rem Starts Tupleproof on Windows. Double-click this file.
rem
rem The first start takes a few minutes, because it fetches Python and the libraries. They stay in this folder and
rem in your user folder, and no administrator rights are needed. If uv (https://docs.astral.sh/uv/) is missing, it
rem is installed for your user first.
setlocal
cd /d "%~dp0"
title Tupleproof
set "PATH=%USERPROFILE%\.local\bin;%PATH%"
rem PowerShell 7 leaves its modules here if this is started from it, and Windows PowerShell stumbles over them.
set "PSModulePath="

where uv >nul 2>nul
if not errorlevel 1 goto page
echo Installing uv, which fetches Python and the libraries...
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
where uv >nul 2>nul
if errorlevel 1 goto failed

:page
if exist "web\dist\index.html" goto libraries
echo Building the page...
where npm >nul 2>nul
if errorlevel 1 (
  echo This needs Node.js. Install it from https://nodejs.org and start this file again.
  goto failed
)
cd web
call npm ci
if errorlevel 1 goto failed
call npm run build
if errorlevel 1 goto failed
cd ..

:libraries
echo Fetching the libraries. The first time this takes a few minutes...
uv sync --locked --python 3.13 --extra server --extra mysql --extra mcp
if errorlevel 1 goto failed

set "TUPLEPROOF_WEB_DIR=web\dist"
echo.
echo Tupleproof is starting. It opens in your browser at http://127.0.0.1:8000
echo To stop it, close this window.
echo.
if not defined CI start "" /min powershell -NoProfile -WindowStyle Hidden -Command "foreach ($i in 1..90) { try { Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8000/readyz | Out-Null; Start-Process http://127.0.0.1:8000; break } catch { Start-Sleep 1 } }"
uv run --no-sync tupleproof serve
if not errorlevel 1 exit /b 0

:failed
echo.
echo That did not work. The lines above say why.
if not defined CI pause
exit /b 1
