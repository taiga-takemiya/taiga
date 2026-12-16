@echo off
rem Starts Hayate without a console window. The Desktop shortcut does the same.
setlocal
set "HAYATE_ROOT=%~dp0.."
set "HAYATE_EXE=%HAYATE_ROOT%\.venv\Scripts\hayatew.exe"
if exist "%HAYATE_EXE%" goto run

chcp 65001 >nul
echo ハヤテはまだインストールされていません。
echo このフォルダーにある install.bat をダブルクリックして、先にインストールしてください。
echo.
pause
exit /b 1

:run
start "" /D "%HAYATE_ROOT%" "%HAYATE_EXE%" %*
exit /b 0
