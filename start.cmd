@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0launcher\bootstrap.ps1" -Root "%~dp0." %*
exit /b %errorlevel%
