@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PATH=%~dp0runtime;%~dp0runtime\Library\bin;%~dp0runtime\Scripts;%PATH%"
set PYTHONUTF8=1
set PYTHONNOUSERSITE=1
"%~dp0runtime\python.exe" "%~dp0app\pahk_tool.py" selftest
pause
