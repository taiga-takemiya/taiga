@echo off
rem Hayate installer. Double-click this file; administrator rights are not needed.
rem It runs install.ps1 from the same folder and keeps the window open so the result can be read.
setlocal
set "HAYATE_OLD_CP="
for /f "tokens=2 delims=:" %%A in ('chcp') do set "HAYATE_OLD_CP=%%A"
if defined HAYATE_OLD_CP set "HAYATE_OLD_CP=%HAYATE_OLD_CP: =%"
if defined HAYATE_OLD_CP set "HAYATE_OLD_CP=%HAYATE_OLD_CP:.=%"
chcp 65001 >nul

rem Opened from inside the ZIP, Explorer copies just this file to a temporary folder: say how to extract.
set "HAYATE_RESULT=1"
if not exist "%~dp0install.ps1" goto notextracted
if not exist "%~dp0..\pyproject.toml" goto notextracted

set "HAYATE_PS=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%HAYATE_PS%" set "HAYATE_PS=powershell.exe"
"%HAYATE_PS%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
set "HAYATE_RESULT=%ERRORLEVEL%"

echo.
if "%HAYATE_RESULT%"=="0" goto finished
echo インストールは完了していません。上のメッセージをご確認ください。
goto finished

:notextracted
echo ハヤテのほかのファイルが見つかりません。ZIP ファイルの中から直接開いた可能性があります。
echo ZIP ファイルを右クリックして［すべて展開］を選び、展開したフォルダーの scripts\install.bat を実行してください。
echo.

:finished
pause
if defined HAYATE_OLD_CP chcp %HAYATE_OLD_CP% >nul 2>&1
exit /b %HAYATE_RESULT%
