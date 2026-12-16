@echo off
rem Hayate installer. Double-click this file; administrator rights are not needed.
rem It runs install.ps1 from the same folder and keeps the window open so the result can be read.
setlocal
set "HAYATE_OLD_CP="
for /f "tokens=2 delims=:" %%A in ('chcp') do set "HAYATE_OLD_CP=%%A"
if defined HAYATE_OLD_CP set "HAYATE_OLD_CP=%HAYATE_OLD_CP: =%"
if defined HAYATE_OLD_CP set "HAYATE_OLD_CP=%HAYATE_OLD_CP:.=%"
chcp 65001 >nul

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
set "HAYATE_RESULT=%ERRORLEVEL%"

echo.
if "%HAYATE_RESULT%"=="0" goto finished
echo インストールは完了していません。上のメッセージをご確認ください。
:finished
pause
if defined HAYATE_OLD_CP chcp %HAYATE_OLD_CP% >nul 2>&1
exit /b %HAYATE_RESULT%
