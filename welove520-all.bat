@echo off
rem welove520 · 多账号同时运行：账号表里每个号各开一个独立窗口
rem 一个号 = 一个进程 = 一套库/锁/六条自动化通道；关掉窗口就是退出那个号
setlocal
cd /d "%~dp0"
set "PY=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
if exist "%PY%" goto run
set "PY=python"
:run
"%PY%" "%~dp0welove520.py" --open-all
if errorlevel 1 pause
exit /b 0
