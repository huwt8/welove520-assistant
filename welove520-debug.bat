@echo off
rem welove520 debug launcher (keeps console, shows traceback)
setlocal
cd /d "%~dp0"
set "PY=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
if exist "%PY%" goto run
set "PY=python"
:run
"%PY%" "%~dp0launcher.pyw" %*
echo.
echo ---- exited with code %ERRORLEVEL% ----
pause
