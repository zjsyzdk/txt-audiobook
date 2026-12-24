@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title TXT Novel to Audiobook
echo ==============================================
echo  Starting local server for TXT -^> Audiobook
echo  Browser will open http://127.0.0.1:8765
echo  Close this window to stop the server.
echo ==============================================
echo.
set "PYEXE="
if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PYEXE=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PYEXE if exist "C:\Windows\py.exe" set "PYEXE=C:\Windows\py.exe -3"
if not defined PYEXE set "PYEXE=python"
%PYEXE% app.py
if errorlevel 1 (
  echo.
  echo Failed to start. Try: python -m pip install edge-tts fastapi uvicorn
  pause
)
