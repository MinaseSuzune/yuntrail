@echo off
setlocal
chcp 65001 >nul
set PYTHONUTF8=1
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0launcher\bootstrap.ps1" -Root "%~dp0." %*
set "launcher_exit_code=%errorlevel%"
echo.
if not "%launcher_exit_code%"=="0" echo YunTrail exited with code %launcher_exit_code%.
pause
exit /b %launcher_exit_code%
