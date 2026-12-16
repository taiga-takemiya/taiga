#Requires -Version 5.1
<#
.SYNOPSIS
    Hayate (ハヤテ) をこのPCで使えるようにします。

.DESCRIPTION
    管理者権限は不要です。何度実行しても安全です（更新にも使えます）。
      1. Windows 10 / 11（64ビット）であることを確認します。
      2. uv（Python と必要な部品を用意するツール）がなければ、公式のインストーラーで入れます。
      3. このフォルダーに専用の Python 環境（.venv）を作ります。
      4. デスクトップとスタートメニューに「Hayate」のショートカットを作ります。
    ふつうは同じフォルダーの install.bat をダブルクリックして実行します。

.PARAMETER NoVoice
    音声入力用の部品を入れません（あとから「uv sync --extra voice」で追加できます）。

.PARAMETER NoShortcuts
    ショートカットを作りません。
#>
[CmdletBinding()]
param(
    [switch]$NoVoice,
    [switch]$NoShortcuts
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $RepoRoot '.venv\Scripts\python.exe'
$Launcher = Join-Path $RepoRoot '.venv\Scripts\hayatew.exe'
$ShortcutName = 'Hayate.lnk'
$UvInstallCommand = 'irm https://astral.sh/uv/install.ps1 | iex'

function Write-Step {
    param([string]$Text)
    Write-Host ''
    Write-Host "== $Text" -ForegroundColor Cyan
}

function Write-Note {
    param([string]$Text)
    Write-Host "   $Text"
}

function Write-Caution {
    param([string]$Text)
    Write-Host "   [注意] $Text" -ForegroundColor Yellow
}

function Stop-Install {
    param([string]$Text)
    Write-Host ''
    Write-Host 'インストールを完了できませんでした。' -ForegroundColor Red
    Write-Host $Text -ForegroundColor Red
    exit 1
}

function Invoke-Tool {
    # Runs a program, shows its output, and returns $true when it succeeded.
    # Programs report progress on the error stream; that must not stop the script.
    param([string]$Program, [string[]]$Arguments, [switch]$Quiet)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if ($Quiet) {
            & $Program @Arguments | Out-Null
        } else {
            & $Program @Arguments | Out-Host
        }
        return ($LASTEXITCODE -eq 0)
    } catch {
        Write-Note $_.Exception.Message
        return $false
    } finally {
        $ErrorActionPreference = $previous
    }
}

function Find-Uv {
    $found = Get-Command 'uv' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($found) { return $found.Path }
    $candidates = @()
    if ($env:UV_INSTALL_DIR) { $candidates += (Join-Path $env:UV_INSTALL_DIR 'uv.exe') }
    if ($env:XDG_BIN_HOME) { $candidates += (Join-Path $env:XDG_BIN_HOME 'uv.exe') }
    if ($env:USERPROFILE) {
        $candidates += (Join-Path $env:USERPROFILE '.local\bin\uv.exe')
        $candidates += (Join-Path $env:USERPROFILE '.cargo\bin\uv.exe')
    }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    return $null
}

function Test-HayateRunning {
    # Is a program from this folder's Python environment running (Hayate itself, usually in the tray)?
    $prefix = (Join-Path $RepoRoot '.venv').TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
    $running = @(Get-Process -ErrorAction SilentlyContinue | Where-Object {
        $path = $null
        try { $path = $_.Path } catch { }  # processes of other users cannot be read
        $path -and $path.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)
    })
    return ($running.Count -gt 0)
}

function New-HayateShortcut {
    param([string]$Folder, [string]$IconPath)
    if (-not $Folder -or -not (Test-Path -LiteralPath $Folder)) { return $false }
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut((Join-Path $Folder $ShortcutName))
    $shortcut.TargetPath = $Launcher
    $shortcut.WorkingDirectory = $RepoRoot
    $shortcut.Description = 'ハヤテ（Hayate）'
    if ($IconPath) { $shortcut.IconLocation = "$IconPath,0" }
    $shortcut.Save()
    return $true
}

try {
    Write-Host 'ハヤテ（Hayate）をインストールします。' -ForegroundColor Green
    Write-Note "フォルダー: $RepoRoot"

    # ---- 1. Windows ---------------------------------------------------------
    Write-Step 'Windows を確認しています'
    $os = [Environment]::OSVersion
    if ($os.Platform -ne [PlatformID]::Win32NT -or $os.Version.Major -lt 10) {
        Stop-Install 'ハヤテには Windows 10 または Windows 11 が必要です。'
    }
    $arch = $env:PROCESSOR_ARCHITEW6432
    if (-not $arch) { $arch = $env:PROCESSOR_ARCHITECTURE }
    if ($arch -ne 'AMD64' -and $arch -ne 'ARM64') {
        Stop-Install "ハヤテには 64 ビット版の Windows が必要です（このPC: $arch）。"
    }
    Write-Note "Windows ビルド $($os.Version.Build)（$arch）"
    if ($arch -eq 'ARM64') {
        Write-Caution 'ARM 版 Windows では動作を確認していません。うまく動かない場合があります。'
    }
    if ($os.Version.Build -lt 19041) {
        Write-Caution 'Windows 10 バージョン 2004 より古いため、一部の機能が制限されます。Windows Update をおすすめします。'
    }
    if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot 'pyproject.toml'))) {
        Stop-Install "ハヤテのファイルが見つかりません: $RepoRoot`nダウンロードしたフォルダーの中の install.bat を実行してください。"
    }

    # ---- 2. uv --------------------------------------------------------------
    Write-Step 'uv（Python と必要な部品を用意するツール）を確認しています'
    $uv = Find-Uv
    if (-not $uv) {
        Write-Note 'uv が見つからないため、公式のインストーラー（astral.sh）を実行します。'
        Write-Note "実行するコマンド: $UvInstallCommand"
        $command = '[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072; ' + $UvInstallCommand
        Invoke-Tool 'powershell.exe' @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', $command) | Out-Null
        $uv = Find-Uv
        if (-not $uv) {
            Stop-Install "uv をインストールできませんでした。インターネット接続を確認して、もう一度お試しください。`n手動で入れる場合: https://docs.astral.sh/uv/"
        }
    }
    Write-Note "uv: $uv"

    # ---- 3. Python environment ---------------------------------------------
    if (Test-HayateRunning) {
        # Its files are in use and could not be replaced.
        Stop-Install "ハヤテが起動中です。先に終了してから、もう一度 install.bat を実行してください。`n（画面右下の通知領域のアイコンを右クリック →「終了」）"
    }
    Write-Step '必要な部品をダウンロードしています（数分かかることがあります）'
    Push-Location -LiteralPath $RepoRoot
    try {
        $voice = -not $NoVoice
        $synced = $false
        if ($voice) {
            Write-Note '実行: uv sync --extra voice'
            $synced = Invoke-Tool $uv @('sync', '--extra', 'voice')
            if (-not $synced) {
                Write-Caution '音声入力用の部品を入れられませんでした。音声入力なしで続けます。'
                $voice = $false
            }
        }
        if (-not $synced) {
            Write-Note '実行: uv sync'
            $synced = Invoke-Tool $uv @('sync')
        }
    } finally {
        Pop-Location
    }
    if (-not $synced) {
        Stop-Install "必要な部品をダウンロードできませんでした。インターネット接続を確認して、もう一度 install.bat を実行してください。"
    }
    if (-not (Test-Path -LiteralPath $VenvPython) -or -not (Test-Path -LiteralPath $Launcher)) {
        Stop-Install "Python 環境を作成できませんでした（$Launcher が見つかりません）。"
    }
    if (-not (Invoke-Tool $VenvPython @('-m', 'hayate', '--version'))) {
        Stop-Install 'インストールしたハヤテを起動できませんでした。もう一度 install.bat を実行してください。'
    }

    # ---- 4. Shortcuts -------------------------------------------------------
    if (-not $NoShortcuts) {
        Write-Step 'ショートカットを作成しています'
        $iconPath = $null
        try {
            $dataDir = Join-Path $env:LOCALAPPDATA 'Hayate'
            if (-not (Test-Path -LiteralPath $dataDir)) { New-Item -ItemType Directory -Path $dataDir -Force | Out-Null }
            $candidate = Join-Path $dataDir 'Hayate.ico'
            if ((Invoke-Tool $VenvPython @('-m', 'hayate', '--make-icon', $candidate) -Quiet) -and (Test-Path -LiteralPath $candidate)) {
                $iconPath = $candidate
            }
        } catch {
            $iconPath = $null  # the shortcut then shows the launcher's own icon
        }
        $made = @()
        try {
            if (New-HayateShortcut ([Environment]::GetFolderPath('Desktop')) $iconPath) { $made += 'デスクトップ' }
            if (New-HayateShortcut ([Environment]::GetFolderPath('Programs')) $iconPath) { $made += 'スタートメニュー' }
        } catch {
            Write-Caution "ショートカットを作成できませんでした: $($_.Exception.Message)"
        }
        if ($made.Count -gt 0) {
            Write-Note ("作成しました: " + ($made -join '、') + ' の「Hayate」')
        } else {
            Write-Caution 'ショートカットがないため、scripts フォルダーの Hayate.bat をダブルクリックして起動してください。'
        }
    }

    # ---- Done ---------------------------------------------------------------
    Write-Host ''
    Write-Host 'インストールが完了しました。' -ForegroundColor Green
    Write-Host ''
    Write-Host '次の手順:'
    Write-Host '  1. デスクトップの「Hayate」をダブルクリックして起動します。'
    Write-Host '  2. 画面の右下に小さなパネルが出ます。「サインイン」が表示されたら押して、'
    Write-Host '     ブラウザーで Claude（Pro / Max プラン）にサインインします。'
    Write-Host '  3. 「メモ帳を開いて」のように入力するか、マイクのボタンで話しかけます。'
    if (-not $voice) {
        Write-Host ''
        Write-Host '  ※ 音声入力は入っていません。文字での依頼は使えます。'
    }
    Write-Host ''
    Write-Host 'うまく動かないときは、パネルの歯車 → 「情報」 → 「動作チェック」をお試しください。'
    exit 0
} catch {
    Stop-Install ("エラー: " + $_.Exception.Message)
}
