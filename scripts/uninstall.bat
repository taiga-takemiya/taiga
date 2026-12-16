@echo off
rem Hayate uninstaller. Double-click this file; administrator rights are not needed.
rem It runs uninstall.ps1 from the same folder (which asks whether to delete the settings too)
rem and keeps the window open so the result can be read.
setlocal
set "HAYATE_OLD_CP="
for /f "tokens=2 delims=:" %%A in ('chcp') do set "HAYATE_OLD_CP=%%A"
if defined HAYATE_OLD_CP set "HAYATE_OLD_CP=%HAYATE_OLD_CP: =%"
if defined HAYATE_OLD_CP set "HAYATE_OLD_CP=%HAYATE_OLD_CP:.=%"
chcp 65001 >nul

set "HAYATE_RESULT=1"
if not exist "%~dp0uninstall.ps1" goto notextracted

set "HAYATE_PS=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%HAYATE_PS%" set "HAYATE_PS=powershell.exe"
"%HAYATE_PS%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall.ps1" -NoPause %*
set "HAYATE_RESULT=%ERRORLEVEL%"
goto finished

:notextracted
echo ハヤテのほかのファイルが見つかりません。展開したハヤテのフォルダーにある scripts\uninstall.bat を実行してください。

:finished
echo.
pause
if defined HAYATE_OLD_CP chcp %HAYATE_OLD_CP% >nul 2>&1
exit /b %HAYATE_RESULT%
