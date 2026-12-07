@echo off
rem welove520 launcher (no console window)
rem Python 3.11 + PySide6 required; falls back to pythonw on PATH
setlocal
cd /d "%~dp0"
set "PYW=%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe"
if exist "%PYW%" goto run
set "PYW=pythonw"
:run
start "" "%PYW%" "%~dp0launcher.pyw"
exit /b 0
