@echo off
rem Hayate uninstaller. Double-click this file; administrator rights are not needed.
rem It runs uninstall.ps1 from the same folder (which asks whether to delete the settings too)
rem and keeps the window open so the result can be read.
setlocal
rem chcp reads from NUL: an answer given on standard input is for PowerShell, not for it.
set "HAYATE_OLD_CP="
for /f "tokens=2 delims=:" %%A in ('chcp ^<nul') do set "HAYATE_OLD_CP=%%A"
if defined HAYATE_OLD_CP set "HAYATE_OLD_CP=%HAYATE_OLD_CP: =%"
if defined HAYATE_OLD_CP set "HAYATE_OLD_CP=%HAYATE_OLD_CP:.=%"
chcp 65001 <nul >nul

set "HAYATE_RESULT=1"
if not exist "%~dp0uninstall.ps1" goto notextracted

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall.ps1" -NoPause %*
set "HAYATE_RESULT=%ERRORLEVEL%"
goto finished

:notextracted
echo ハヤテのほかのファイルが見つかりません。展開したハヤテのフォルダーにある scripts\uninstall.bat を実行してください。

:finished
echo.
pause
if defined HAYATE_OLD_CP chcp %HAYATE_OLD_CP% <nul >nul 2>&1
exit /b %HAYATE_RESULT%
