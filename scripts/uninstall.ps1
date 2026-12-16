#Requires -Version 5.1
<#
.SYNOPSIS
    Hayate (ハヤテ) のショートカットと自動起動の設定を削除します。

.DESCRIPTION
    管理者権限は不要です。ハヤテのフォルダー自体は削除しません。このあと手動で削除できます。
    設定・ログ・音声モデル（%LOCALAPPDATA%\Hayate）も削除するかは、途中で尋ねます。
    実行方法: 同じフォルダーの uninstall.bat をダブルクリックします。

.PARAMETER RemoveData
    設定・ログ・音声モデル（%LOCALAPPDATA%\Hayate）も、尋ねずに削除します。

.PARAMETER NoPause
    終了時にキー入力を待ちません。
#>
[CmdletBinding()]
param(
    [switch]$RemoveData,
    [switch]$NoPause
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPrefix = (Join-Path $RepoRoot '.venv').TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
$ShortcutName = 'Hayate.lnk'
$RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$RunValue = 'Hayate'
$DataDir = $null
if ($env:LOCALAPPDATA) { $DataDir = Join-Path $env:LOCALAPPDATA 'Hayate' }

function Write-Note {
    param([string]$Text)
    Write-Host "   $Text"
}

function Wait-BeforeClosing {
    if ($NoPause) { return }
    try {
        Write-Host ''
        Read-Host 'Enter キーを押すと閉じます' | Out-Null
    } catch { }
}

$exitCode = 0
try {
    Write-Host 'ハヤテ（Hayate）のショートカットと自動起動を削除します。' -ForegroundColor Green

    # A running Hayate would keep its files open and put the autostart entry back.
    $running = @(Get-Process -ErrorAction SilentlyContinue | Where-Object {
        $path = $null
        try { $path = $_.Path } catch { }  # processes of other users cannot be read
        $path -and $path.StartsWith($VenvPrefix, [System.StringComparison]::OrdinalIgnoreCase)
    })
    if ($running.Count -gt 0) {
        Write-Host ''
        Write-Host 'ハヤテが起動中です。先に終了してください。' -ForegroundColor Red
        Write-Host '（画面右下の通知領域のアイコンを右クリック →「終了」）' -ForegroundColor Red
        Wait-BeforeClosing
        exit 1
    }

    foreach ($folder in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))) {
        if (-not $folder) { continue }
        $shortcut = Join-Path $folder $ShortcutName
        if (Test-Path -LiteralPath $shortcut) {
            Remove-Item -LiteralPath $shortcut -Force
            Write-Note "削除しました: $shortcut"
        }
    }

    $entry = Get-ItemProperty -Path $RunKey -Name $RunValue -ErrorAction SilentlyContinue
    if ($entry) {
        Remove-ItemProperty -Path $RunKey -Name $RunValue
        Write-Note '自動起動の設定を削除しました。'
    }

    if ($DataDir -and (Test-Path -LiteralPath $DataDir)) {
        $removeData = [bool]$RemoveData
        if (-not $removeData) {
            Write-Host ''
            Write-Host "設定・ログ・音声モデルが残っています: $DataDir"
            Write-Host 'これも削除する場合は y を入力して Enter キーを、残す場合は Enter キーだけを押してください。'
            $answer = ''
            try { $answer = Read-Host '削除しますか？ (y/N)' } catch { }  # no console input: keep the data
            $removeData = "$answer".Trim() -match '^[yｙ]'  # -match ignores case; ｙ: the input method may be on
        }
        if ($removeData) {
            Remove-Item -LiteralPath $DataDir -Recurse -Force
            Write-Note "設定・ログ・音声モデルを削除しました: $DataDir"
        } else {
            Write-Note "設定・ログ・音声モデルは残してあります: $DataDir"
        }
    }

    Write-Host ''
    Write-Host '完了しました。' -ForegroundColor Green
    Write-Note "ハヤテのフォルダーは、このあと削除してかまいません: $RepoRoot"
    Write-Note 'Claude のサインイン情報と uv は、ほかのアプリでも使われるため残してあります。'
} catch {
    Write-Host ''
    Write-Host ("エラー: " + $_.Exception.Message) -ForegroundColor Red
    $exitCode = 1
}
Wait-BeforeClosing
exit $exitCode
