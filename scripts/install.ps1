#Requires -Version 5.1
<#
.SYNOPSIS
    Hayate (ハヤテ) をこのPCで使えるようにします。

.DESCRIPTION
    管理者権限は不要です。何度実行しても安全です（更新にも使えます）。
      1. Windows 10 / 11（64ビット）であることと、このフォルダーの場所を確認します。
      2. ハヤテが起動中なら（別のフォルダーのものも含めて）、終了してもらいます。
      3. uv（Python と必要な部品を用意するツール）がないか古ければ、決まった版を公式のインストーラーで入れます。
      4. このフォルダーに専用の Python 環境（.venv）を作ります。Python も uv が用意します。
      5. デスクトップとスタートメニューに「Hayate」のショートカットを作り、
         Windows の「設定」→「アプリ」に「ハヤテ（Hayate）」を登録します。
    ふつうは同じフォルダーの install.bat をダブルクリックして実行します。
    uv の出力は、同じフォルダーの install-log.txt に残します。

.PARAMETER NoVoice
    音声入力用の部品を入れません（あとから入れる場合は、-NoVoice を付けずに install.bat をもう一度実行します）。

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
$BundledClaude = Join-Path $RepoRoot '.venv\Lib\site-packages\claude_agent_sdk\_bundled\claude.exe'
$LogPath = Join-Path $PSScriptRoot 'install-log.txt'
$ShortcutName = 'Hayate.lnk'
$DisplayName = 'ハヤテ（Hayate）'
$RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$RunValueName = 'Hayate'
$MaxRunCommand = 260  # as in hayate/ui/autostart.py: Windows ignores longer Run commands
$UninstallKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Hayate'
$ExtractFirst = 'ZIP ファイルを右クリックして［すべて展開］を選び、展開したフォルダーの scripts\install.bat を実行してください。'

# uv: the version this installer is tested with (the CI installer job). A uv already on the PC is used
# only when it is at least this version. The bootstrap is uv's official installer script from uv's own
# GitHub release (by Astral, the makers of uv); it runs only if its SHA-256 matches.
$UvVersion = [version]'0.13.16'
$UvInstallerUrl = 'https://github.com/astral-sh/uv/releases/download/0.13.16/uv-installer.ps1'
$UvInstallerSha256 = 'D7B01A154C2540706188531EB2AC608FBCCDA36B24E038A8B404BDDB11A3F5F0'

$FailureText = @{
    network     = "インターネットから必要な部品をダウンロードできませんでした。`nインターネットにつながっているか確認してから、もう一度 install.bat を実行してください。`n会社や学校のネットワーク（プロキシ）では、管理者への相談が必要なことがあります。"
    certificate = "インターネットの通信が安全か確認できなかったため、ダウンロードを中止しました。`nPC の日付と時刻が正しいか確認してください。セキュリティソフトが通信を検査している場合は、その設定も確認してから、もう一度 install.bat を実行してください。"
    disk        = "ディスクの空き容量が足りません。`n不要なファイルを削除して C ドライブ（とこのフォルダーのあるドライブ）に 2 GB 以上の空きを作ってから、もう一度 install.bat を実行してください。"
    busy        = "ファイルを書き換えられませんでした。ほかのプログラムが使っている可能性があります。`nPC を再起動してから、もう一度 install.bat を実行してください。"
    other       = "必要な部品を用意できませんでした。もう一度 install.bat を実行してください。"
}

$script:LogEnabled = $true
$script:ToolLines = @()
$script:OtherFolders = @()
$script:OldUv = @()
$script:Uv = $null
$script:UvInstalledTo = $null
$script:ShellLinkReady = $null  # see Test-ShellLink

# ---- output and the log file ---------------------------------------------------

function Start-Log {
    # install-log.txt next to this script keeps uv's own lines, so that an error message can name it.
    # UTF-8 with a BOM, so that Notepad shows the Japanese text correctly.
    try {
        $header = 'ハヤテ（Hayate）インストールの記録 ' + (Get-Date).ToString('yyyy-MM-dd HH:mm:ss') + "`r`n"
        [System.IO.File]::WriteAllText($LogPath, $header, (New-Object System.Text.UTF8Encoding($true)))
    } catch {
        $script:LogEnabled = $false  # a folder that cannot be written: go on without a log
    }
}

function Add-LogLine {
    param([string]$Text)
    if (-not $script:LogEnabled) { return }
    try {
        [System.IO.File]::AppendAllText($LogPath, $Text + "`r`n", (New-Object System.Text.UTF8Encoding($true)))
    } catch {
        $script:LogEnabled = $false
    }
}

function Write-Step {
    param([string]$Text)
    Write-Host ''
    Write-Host "== $Text" -ForegroundColor Cyan
    Add-LogLine "== $Text"
}

function Write-Note {
    param([string]$Text)
    Write-Host "   $Text"
    Add-LogLine "   $Text"
}

function Write-Caution {
    param([string]$Text)
    Write-Host "   [注意] $Text" -ForegroundColor Yellow
    Add-LogLine "   [注意] $Text"
}

function Stop-Install {
    param([string]$Text, [string]$Title = 'インストールを完了できませんでした。', [switch]$ShowLog)
    Write-Host ''
    Write-Host $Title -ForegroundColor Red
    Write-Host $Text -ForegroundColor Red
    Add-LogLine $Title
    Add-LogLine $Text
    if ($ShowLog -and $script:LogEnabled) {
        Write-Host ''
        Write-Host "詳しい記録: $LogPath"
    }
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

function Invoke-Logged {
    # Like Invoke-Tool, but every line the program writes (both streams) is shown, kept in the log file
    # and in $script:ToolLines for Get-FailureKind.
    param([string]$Program, [string[]]$Arguments)
    $script:ToolLines = New-Object System.Collections.Generic.List[string]
    Add-LogLine ('> ' + $Program + ' ' + ($Arguments -join ' '))
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $code = 1
    try {
        & $Program @Arguments 2>&1 | ForEach-Object {
            # A line from the error stream arrives as an ErrorRecord; an empty one would print as its type name.
            $line = if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.Exception.Message } else { "$_" }
            $script:ToolLines.Add($line)
            Write-Host "   $line"
            Add-LogLine "   $line"
        }
        $code = $LASTEXITCODE
    } catch {
        $script:ToolLines.Add($_.Exception.Message)
        Write-Note $_.Exception.Message
        $code = 1
    } finally {
        $ErrorActionPreference = $previous
    }
    Add-LogLine "   (終了コード $code)"
    return ($code -eq 0)
}

# What uv's (or .NET's) own error lines point to, checked in this order. Windows writes its error texts in the
# PC's language, so the "(os error N)" codes that uv adds count too.
$FailurePatterns = [ordered]@{
    disk        = @('\(os error (112|39|28)\)', 'not enough space', 'no space left', 'disk (is )?full', '空き領域', 'ディスクがいっぱい')
    certificate = @('invalid peer certificate', 'UnknownIssuer', 'certificate', 'self[- ]signed', '--system-certs',
        'trust relationship', 'SSL/TLS', '証明書', '信頼関係')
    busy        = @('\(os error (5|32|33)\)', 'access is denied', 'being used by another process', 'アクセスが拒否', '別のプロセスが使用中')
    network     = @('error sending request', 'dns error', 'failed to lookup address', 'tcp connect error', 'tunnel error',
        'client error \(Connect\)', 'connection (was )?(refused|reset|closed|aborted)', 'timed out', 'request failed after',
        'Failed to fetch', 'Failed to download', 'network is unreachable', 'no such host', 'Proxy Authentication',
        'HTTP status (server error|client error \((403|407|408|429))', 'remote name could not be resolved', 'unable to connect',
        '\(os error (10050|10051|10053|10054|10060|10061|10064|10065|11001|11002|11004)\)', 'リモート', '接続できません', 'タイムアウト')
}

function Get-FailureKind {
    # 'disk', 'certificate', 'busy', 'network' or 'other'.
    param([string[]]$Lines)
    $text = (@($Lines) | ForEach-Object { "$_" }) -join "`n"
    foreach ($kind in $FailurePatterns.Keys) {
        if ($text -match ('(?i)' + ($FailurePatterns[$kind] -join '|'))) { return $kind }
    }
    return 'other'
}

function Stop-UvFailure {
    param([string]$Kind)
    Add-LogLine "   (原因の分類: $Kind)"
    Stop-Install $FailureText[$Kind] -ShowLog
}

# ---- paths -------------------------------------------------------------------

function ConvertTo-PlainPath {
    # A path for comparing: backslashes, no quotes, no trailing separator. (Windows ignores case.)
    param([string]$Path)
    if (-not $Path) { return '' }
    return $Path.Trim().Trim('"').Replace('/', '\').TrimEnd('\')
}

function Test-SamePath {
    param([string]$A, [string]$B)
    $first = ConvertTo-PlainPath $A
    $second = ConvertTo-PlainPath $B
    return ($first -ne '' -and [string]::Equals($first, $second, [System.StringComparison]::OrdinalIgnoreCase))
}

function Test-PathUnder {
    # Is $Path the folder $Folder or inside it?
    param([string]$Path, [string]$Folder)
    $inner = ConvertTo-PlainPath $Path
    $outer = ConvertTo-PlainPath $Folder
    if ($inner -eq '' -or $outer -eq '') { return $false }
    return ([string]::Equals($inner, $outer, [System.StringComparison]::OrdinalIgnoreCase) -or
        $inner.StartsWith($outer + '\', [System.StringComparison]::OrdinalIgnoreCase))
}

function Get-InstallFolder {
    # The Hayate folder of a program in its environment: C:\x\taiga-main\.venv\Scripts\hayatew.exe -> C:\x\taiga-main.
    param([string]$Path)
    if ((ConvertTo-PlainPath $Path) -match '(?i)^(.+?)\\\.venv\\Scripts\\[^\\]+$') { return $Matches[1] }
    return $null
}

function Add-OtherFolder {
    # Remembers another Hayate folder (an earlier copy), to name at the end.
    param([string]$Folder)
    if (-not $Folder -or (Test-SamePath $Folder $RepoRoot)) { return }
    foreach ($known in $script:OtherFolders) {
        if (Test-SamePath $known $Folder) { return }
    }
    $script:OtherFolders += (ConvertTo-PlainPath $Folder)
}

function Test-HayateFolder {
    # Does $Folder hold a copy of Hayate (its pyproject.toml and its install and uninstall scripts)?
    param([string]$Folder)
    if (-not $Folder) { return $false }
    foreach ($name in @('pyproject.toml', 'scripts\install.ps1', 'scripts\uninstall.ps1')) {
        $path = $null
        try { $path = Join-Path $Folder $name -ErrorAction Stop } catch { return $false }  # e.g. a drive that is not there
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $false }
    }
    return $true
}

function Get-HoldingHayateFolder {
    # The Hayate folders that hold $Folder: a new ZIP extracted into an old Hayate folder.
    param([string]$Folder)
    $found = @()
    $current = ConvertTo-PlainPath $Folder
    while ($current -match '^(.+)\\[^\\]+$') {
        $current = $Matches[1]
        if (Test-HayateFolder $current) { $found += $current }
    }
    return $found
}

function Join-Candidate {
    # $Folder\$Name, or nothing when $Folder cannot be used (Join-Path fails for a drive that is not there).
    param([string]$Folder, [string]$Name)
    if (-not $Folder) { return }
    try { Join-Path $Folder $Name -ErrorAction Stop } catch { }
}

function Get-SuggestedFolder {
    # A good place for Hayate: outside OneDrive and the temporary folders, with a short path.
    if (-not $env:USERPROFILE) { return 'C:\Users\（名前）\Hayate' }
    try { return (Join-Path $env:USERPROFILE 'Hayate' -ErrorAction Stop) } catch { return ($env:USERPROFILE.TrimEnd('\') + '\Hayate') }
}

function Get-TempFolder {
    # This user's temporary folders. Left out: one that is the user's own folder, a folder above it or a
    # drive root, which Windows gives when TEMP and TMP are not set (or set that way): everything is in it.
    $folders = @()
    try { $folders += [System.IO.Path]::GetTempPath() } catch { }
    foreach ($value in @($env:TEMP, $env:TMP)) {
        if ($value) { $folders += $value }
    }
    if ($env:LOCALAPPDATA) { $folders += (Join-Candidate $env:LOCALAPPDATA 'Temp') }
    $result = @()
    foreach ($folder in $folders) {
        $plain = ConvertTo-PlainPath $folder
        if ($plain -eq '' -or $plain -match '^[A-Za-z]:$' -or $plain -match '^\\\\[^\\]+\\[^\\]+$') { continue }
        if ($env:USERPROFILE -and (Test-PathUnder $env:USERPROFILE $plain)) { continue }
        $result += $plain
    }
    return $result
}

function Test-OpenedFromArchive {
    # A file opened from inside a ZIP runs from a copy in a temporary folder that is removed later:
    # Explorer uses %TEMP%\Temp1_<name>.zip\, 7-Zip %TEMP%\7zO<number>\, WinRAR %TEMP%\Rar$EX<number>\.
    param([string]$Folder)
    return ((ConvertTo-PlainPath $Folder) -match '(?i)\\(Temp\d*_[^\\]*\.zip|7zO[0-9A-F]+|Rar\$(EX|DI)[^\\]*)(\\|$)')
}

function Find-TempFolder {
    # The temporary folder that holds $Folder ($null when there is none).
    param([string]$Folder, [string[]]$TempFolders)
    foreach ($temp in @($TempFolders)) {
        if ($temp -and (Test-PathUnder $Folder $temp)) { return $temp }
    }
    return $null
}

function Get-OneDriveRoot {
    # The OneDrive folder that holds $Folder (a Desktop or Documents backed up to OneDrive is inside it).
    param([string]$Folder)
    foreach ($name in @('OneDrive', 'OneDriveConsumer', 'OneDriveCommercial')) {
        $root = [Environment]::GetEnvironmentVariable($name)
        if ($root -and (Test-PathUnder $Folder $root)) { return $root }
    }
    return $null
}

function Confirm-OutsideOneDrive {
    $root = Get-OneDriveRoot $RepoRoot
    if (-not $root) { return }
    $suggestion = Get-SuggestedFolder
    Write-Caution "このフォルダーは OneDrive の中にあります: $RepoRoot"
    Write-Note 'このままだと、ハヤテの部品（約 700 MB、約 5,600 個のファイル）がすべて OneDrive に同期（アップロード）されます。'
    Write-Note "OneDrive の外のフォルダー（例: $suggestion）にこのフォルダーを移動して、そこで scripts\install.bat を実行することをおすすめします。"
    Write-Host ''
    Write-Host 'このままインストールを続ける場合は y を入力して Enter キーを、やめる場合は Enter キーだけを押してください。'
    $answer = Read-Answer '続けますか？ (y/N)'  # nothing to read: do not continue
    if ("$answer".Trim() -match '^[yｙ]') {  # -match ignores case; ｙ: the input method may be on
        Add-LogLine '   続けます（OneDrive の中）'
        return
    }
    Stop-Install -Title 'インストールを中止しました。' -Text "OneDrive の外のフォルダー（例: $suggestion）にこのフォルダーを移動してから、そこで scripts\install.bat を実行してください。"
}

# ---- a running Hayate (from any folder) ----------------------------------------

function Get-HayateFolderFromCommandLine {
    # A Python started by the launcher names it: "...\pythonw.exe" "C:\x\.venv\Scripts\hayatew.exe" --hidden.
    param([string]$CommandLine)
    if ($CommandLine -match '(?i)"([^"]+?)[\\/]\.venv[\\/]Scripts[\\/]hayatew?\.exe"') { return (ConvertTo-PlainPath $Matches[1]) }
    if ($CommandLine -match '(?i)(?:^|\s)([^\s"]+?)[\\/]\.venv[\\/]Scripts[\\/]hayatew?\.exe(?:\s|$)') { return (ConvertTo-PlainPath $Matches[1]) }
    return $null
}

function Select-HayateProcess {
    # Picks Hayate out of Win32_Process-like objects (ProcessId, Name, ExecutablePath, CommandLine,
    # SessionId): its launcher ...\.venv\Scripts\hayatew.exe or hayate.exe from any folder, or a Python
    # that runs Hayate (the launcher as its script, or -m hayate). Only this sign-in session counts.
    param([object[]]$Processes, [int]$SessionId, [int]$OwnId)
    $found = @()
    foreach ($process in @($Processes)) {
        if ($null -eq $process) { continue }
        if ([int]$process.SessionId -ne $SessionId -or [int]$process.ProcessId -eq $OwnId) { continue }
        $name = [string]$process.Name
        $path = [string]$process.ExecutablePath
        $command = [string]$process.CommandLine
        $isHayate = $false
        $folder = $null
        if ((ConvertTo-PlainPath $path) -match '(?i)^(.+?)\\\.venv\\Scripts\\hayatew?\.exe$') {
            $isHayate = $true
            $folder = $Matches[1]
        } elseif ($name -match '(?i)^pythonw?\.exe$') {
            $folder = Get-HayateFolderFromCommandLine $command
            if ($folder) {
                $isHayate = $true
            } elseif ($command -match '(?i)(?:^|\s)-m\s*hayate(?:\s|$)') {
                $isHayate = $true
                $folder = Get-InstallFolder $path
            }
        } elseif (-not $path -and $name -match '(?i)^hayatew?\.exe$') {
            $isHayate = $true  # its path cannot be read, for example when it runs as administrator
        }
        if ($isHayate) {
            $found += [pscustomobject]@{ Id = [int]$process.ProcessId; Name = $name; Folder = $folder }
        }
    }
    return $found
}

function Get-HayateProcess {
    $session = (Get-Process -Id $PID).SessionId
    try {
        $all = @(Get-CimInstance -ClassName Win32_Process -ErrorAction Stop -Filter "Name = 'hayatew.exe' OR Name = 'hayate.exe' OR Name = 'pythonw.exe' OR Name = 'python.exe'")
    } catch {
        # No WMI: the launchers by path, and this folder's Pythons (command lines cannot be read).
        $found = @()
        foreach ($process in @(Get-Process -Name 'hayatew', 'hayate', 'pythonw', 'python' -ErrorAction SilentlyContinue)) {
            if ($process.SessionId -ne $session) { continue }
            $path = $null
            try { $path = $process.Path } catch { }  # processes of other users cannot be read
            $folder = Get-InstallFolder $path
            $isLauncher = $process.ProcessName -match '^hayatew?$'
            if (($isLauncher -and ($folder -or -not $path)) -or ($folder -and (Test-SamePath $folder $RepoRoot))) {
                $found += [pscustomobject]@{ Id = $process.Id; Name = $process.ProcessName + '.exe'; Folder = $folder }
            }
        }
        return $found
    }
    return Select-HayateProcess -Processes $all -SessionId $session -OwnId $PID
}

function Wait-HayateGone {
    # Waits up to $Seconds for every Hayate to end; returns the ones still running.
    param([int]$Seconds)
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ($true) {
        $left = @(Get-HayateProcess)
        if ($left.Count -eq 0 -or (Get-Date) -ge $deadline) { return $left }
        Start-Sleep -Milliseconds 500
    }
}

function Test-ConsoleInput {
    # Can the user answer at the keyboard? (Not when the input comes from a file or a pipe.)
    try { return -not [Console]::IsInputRedirected } catch { return $true }
}

function Read-Answer {
    # A line the user typed, or the next line of standard input when the answer comes from a file or a
    # pipe: an answer given that way never reached Read-Host of Windows PowerShell, which reads the
    # console. $null when there is nothing to read.
    param([string]$Prompt)
    try {
        if ([Console]::IsInputRedirected) {
            Write-Host "${Prompt}: " -NoNewline
            $line = [Console]::In.ReadLine()
            Write-Host "$line"
            return $line
        }
        return Read-Host $Prompt
    } catch {
        return $null
    }
}

function Close-RunningHayate {
    # A running Hayate keeps its files open, and every copy shares one lock and one data folder: the new
    # copy would only bring up the old one. Ask the user to quit it, close it after a yes, and wait.
    $running = @(Get-HayateProcess)
    if ($running.Count -eq 0) { return }
    Write-Step 'ハヤテが起動中です'
    Write-Note 'インストールの前に、ハヤテを終了する必要があります。'
    foreach ($process in $running) { Add-OtherFolder $process.Folder }
    $folders = @($running | ForEach-Object { if ($_.Folder) { $_.Folder } else { '（場所は不明）' } } | Sort-Object -Unique)
    foreach ($folder in $folders) { Write-Note "起動中のハヤテ: $folder" }
    Add-LogLine ('   プロセス: ' + (($running | ForEach-Object { '{0} {1}' -f $_.Id, $_.Name }) -join ', '))
    Write-Note '画面右下の通知領域（タスクトレイ）にあるハヤテのアイコンを右クリックして、「終了」を選んでください。'
    Write-Note 'アイコンが見えないときは、通知領域の「^」を押すと表示されます。'
    $interactive = Test-ConsoleInput
    while ($true) {
        Write-Host ''
        Write-Host '終了したら Enter キーを押してください。'
        Write-Host 'こちらで終了させる場合は、y を入力して Enter キーを押してください（作業の途中なら中断されます）。'
        $answer = Read-Answer 'こちらで終了させますか？ (y/N)'
        $stopFailed = $false
        if ("$answer".Trim() -match '^[yｙ]') {
            Write-Note 'ハヤテを終了させています…'
            $ids = @(Get-HayateProcess | ForEach-Object { $_.Id })
            Add-LogLine ('   終了させます: ' + ($ids -join ', '))
            if ($ids.Count -gt 0) {
                $problems = $null
                Stop-Process -Id $ids -Force -ErrorAction SilentlyContinue -ErrorVariable problems
                if ($problems) { $stopFailed = $true }
            }
        }
        $left = @(Wait-HayateGone 15)
        if ($left.Count -eq 0) {
            Write-Note 'ハヤテの終了を確認しました。'
            return
        }
        if (-not $interactive -or $null -eq $answer) {
            Stop-Install 'ハヤテが起動中のため、インストールできません。ハヤテを終了してから、もう一度 install.bat を実行してください。'
        }
        Write-Caution 'ハヤテはまだ起動しています。'
        if ($stopFailed) {
            Write-Note 'こちらからは終了させられませんでした。通知領域のアイコンから終了するか、PC を再起動してください。'
        }
    }
}

# ---- uv ----------------------------------------------------------------------

function Get-UvVersion {
    param([string]$Path)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $text = & $Path --version 2>$null | Select-Object -First 1
        if ("$text" -match '^uv\s+(\d+)\.(\d+)\.(\d+)') {
            return [version]('{0}.{1}.{2}' -f $Matches[1], $Matches[2], $Matches[3])
        }
    } catch {
        Add-LogLine ('   ' + $_.Exception.Message)
    } finally {
        $ErrorActionPreference = $previous
    }
    return $null
}

function Get-SavedPathFolder {
    # The folders of the user's and the PC's PATH as saved in Windows. uv's installer adds its folder there,
    # but this process still has the PATH it started with.
    $folders = @()
    foreach ($scope in @('User', 'Machine')) {
        $value = $null
        try { $value = [Environment]::GetEnvironmentVariable('Path', $scope) } catch { }
        foreach ($part in ("$value" -split ';')) {
            $part = $part.Trim().Trim('"')
            if ($part) { $folders += [Environment]::ExpandEnvironmentVariables($part) }
        }
    }
    return $folders
}

function Get-UvCandidate {
    # The uv.exe files that exist, from Get-UvPlace.
    foreach ($path in @(Get-UvPlace)) {
        if (Test-Path -LiteralPath $path -PathType Leaf) { $path }
    }
}

function Get-UvPlace {
    # Where uv may be, once each: the folder uv's installer said it installed to, every uv.exe on PATH, the
    # places the installer uses (its $HOME is HOMEDRIVE + HOMEPATH in Windows PowerShell, which may differ
    # from USERPROFILE), and the PATH saved in Windows.
    $paths = @()
    if ($script:UvInstalledTo) { $paths += (Join-Candidate $script:UvInstalledTo 'uv.exe') }
    $paths += @(Get-Command 'uv' -CommandType Application -All -ErrorAction SilentlyContinue | ForEach-Object { $_.Path })
    foreach ($dir in @($env:UV_INSTALL_DIR, $env:CARGO_DIST_FORCE_INSTALL_DIR, $env:XDG_BIN_HOME)) {
        $paths += (Join-Candidate $dir 'uv.exe')
    }
    $paths += (Join-Candidate $env:XDG_DATA_HOME '..\bin\uv.exe')
    foreach ($base in @($env:USERPROFILE, $HOME)) {
        $paths += (Join-Candidate $base '.local\bin\uv.exe')
        $paths += (Join-Candidate $base '.cargo\bin\uv.exe')
    }
    foreach ($dir in @(Get-SavedPathFolder)) { $paths += (Join-Candidate $dir 'uv.exe') }
    $seen = @{}
    foreach ($path in $paths) {
        if (-not $path) { continue }
        $key = (ConvertTo-PlainPath $path).ToLowerInvariant()
        if ($seen.ContainsKey($key)) { continue }
        $seen[$key] = $true
        $path
    }
}

function Find-Uv {
    # The first uv that is at least $UvVersion; older ones are listed in $script:OldUv.
    $script:OldUv = @()
    foreach ($path in @(Get-UvCandidate)) {
        $version = Get-UvVersion $path
        if ($version -and $version -ge $UvVersion) {
            return [pscustomobject]@{ Path = $path; Version = $version }
        }
        $label = if ($version) { "$version" } else { 'バージョン不明' }
        $script:OldUv += "$path（$label）"
    }
    return $null
}

function Install-PinnedUv {
    Write-Note "uv $UvVersion を、開発元（Astral 社）が GitHub で公開している公式のインストーラーで入れます。"
    Write-Note "ダウンロード元: $UvInstallerUrl"
    $file = Join-Path ([System.IO.Path]::GetTempPath()) ('hayate-uv-installer-' + [guid]::NewGuid().ToString('N') + '.ps1')
    try {
        try {
            [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072  # TLS 1.2
            Invoke-WebRequest -Uri $UvInstallerUrl -OutFile $file -UseBasicParsing
        } catch {
            Add-LogLine ('   ' + $_.Exception.Message)
            $kind = Get-FailureKind @($_.Exception.Message)
            if ($kind -ne 'certificate' -and $kind -ne 'disk') { $kind = 'network' }
            Stop-UvFailure $kind
        }
        $hash = (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash
        if ($hash -ne $UvInstallerSha256) {
            Add-LogLine "   SHA-256: $hash（正しい値: $UvInstallerSha256）"
            Stop-Install "ダウンロードした uv のインストーラーが正しいものと一致しなかったため、実行しませんでした。`n時間をおいて、もう一度 install.bat を実行してください。" -ShowLog
        }
        $powershell = Join-Path $PSHOME 'powershell.exe'
        if (-not (Test-Path -LiteralPath $powershell)) { $powershell = 'powershell.exe' }
        $installed = Invoke-Logged $powershell @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $file)
        foreach ($line in $script:ToolLines) {
            if ("$line" -match '^\s*installing to (.+?)\s*$') { $script:UvInstalledTo = $Matches[1] }
        }
        if (-not $installed) {
            $kind = Get-FailureKind $script:ToolLines
            if ($kind -eq 'other') { $kind = 'network' }  # the installer mostly downloads
            Stop-UvFailure $kind
        }
    } finally {
        Remove-Item -LiteralPath $file -Force -ErrorAction SilentlyContinue
    }
}

function Get-SystemProxy {
    # The proxy that the Windows settings give for this address ('' when there is none).
    param([string]$Address)
    try {
        $target = New-Object System.Uri($Address)
        $system = [System.Net.WebRequest]::GetSystemWebProxy()
        if ($system.IsBypassed($target)) { return '' }
        $proxy = $system.GetProxy($target)
        if ($proxy -and $proxy.AbsoluteUri -ne $target.AbsoluteUri) {
            return $proxy.GetLeftPart([System.UriPartial]::Authority)
        }
    } catch {
        Add-LogLine ('   ' + $_.Exception.Message)
    }
    return ''
}

function Set-UvEnvironment {
    # How uv runs (this process and its children only):
    # - with the Windows certificate store, as browsers do: security software that inspects HTTPS puts its
    #   own root certificate there, which uv's bundled roots would not trust (UV_SYSTEM_CERTS is the current
    #   name of UV_NATIVE_TLS; the old name only prints a warning in uv 0.13);
    # - always with uv's own Python, never one already on the PC, which may be removed later or be the
    #   Microsoft Store one (UV_PYTHON_PREFERENCE would conflict with this, so it is removed);
    # - through the proxy of the Windows settings: uv itself reads only HTTPS_PROXY.
    foreach ($name in @('UV_NATIVE_TLS', 'UV_PYTHON_PREFERENCE', 'UV_NO_MANAGED_PYTHON', 'UV_PROJECT_ENVIRONMENT', 'UV_OFFLINE')) {
        Remove-Item -LiteralPath "Env:$name" -ErrorAction SilentlyContinue
    }
    $env:UV_SYSTEM_CERTS = '1'
    $env:UV_MANAGED_PYTHON = '1'
    $env:UV_PYTHON_DOWNLOADS = 'automatic'
    Add-LogLine '   UV_SYSTEM_CERTS=1 UV_MANAGED_PYTHON=1 UV_PYTHON_DOWNLOADS=automatic'
    if (-not ($env:HTTPS_PROXY -or $env:ALL_PROXY)) {
        $proxy = Get-SystemProxy 'https://pypi.org/'
        if ($proxy) {
            $env:HTTPS_PROXY = $proxy
            Write-Note "Windows のプロキシ設定を使います: $proxy"
        }
    }
}

function Get-PythonVersion {
    # The Python version in .python-version (for example 3.13).
    try {
        foreach ($line in [System.IO.File]::ReadAllLines((Join-Path $RepoRoot '.python-version'))) {
            if ($line.Trim() -match '^(\d+\.\d+(\.\d+)?)$') { return $Matches[1] }
        }
    } catch {
        Add-LogLine ('   ' + $_.Exception.Message)
    }
    return '3.13'
}

function Get-PythonRequest {
    # Always uv's x64 CPython, also on Windows on ARM, where it runs under emulation: claude-agent-sdk has
    # only an x64 wheel with the bundled Claude Code (claude.exe) for Windows.
    param([string]$Version)
    return "cpython-$Version-windows-x86_64-none"
}

# ---- shortcuts, autostart and Settings → Apps ----------------------------------

function New-HayateIcon {
    # The app's mark as an .ico in the data folder, for the shortcuts and Settings → Apps ($null if it fails;
    # the shortcut then shows the launcher's own icon).
    try {
        $dataDir = Join-Path $env:LOCALAPPDATA 'Hayate'
        [void][System.IO.Directory]::CreateDirectory($dataDir)
        $candidate = Join-Path $dataDir 'Hayate.ico'
        if ((Invoke-Tool $VenvPython @('-m', 'hayate', '--make-icon', $candidate) -Quiet) -and (Test-Path -LiteralPath $candidate)) {
            return $candidate
        }
    } catch {
        Add-LogLine ('   ' + $_.Exception.Message)
    }
    return $null
}

# Shortcuts are written through IShellLinkW, the shell's own interface. WScript.Shell keeps a shortcut's
# paths in the ANSI code page: a folder name that the code page cannot hold (Japanese on a Windows set to
# another language) fails there with "Value does not fall within the expected range".
$ShellLinkSource = @'
using System;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Text;

namespace HayateSetup
{
    [ComImport, Guid("00021401-0000-0000-C000-000000000046")]
    internal class ShellLinkObject { }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("000214F9-0000-0000-C000-000000000046")]
    internal interface IShellLinkW
    {
        void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder file, int size, IntPtr findData, uint flags);
        void GetIDList(out IntPtr idList);
        void SetIDList(IntPtr idList);
        void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder name, int size);
        void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string name);
        void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder folder, int size);
        void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string folder);
        void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder arguments, int size);
        void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string arguments);
        void GetHotkey(out short hotkey);
        void SetHotkey(short hotkey);
        void GetShowCmd(out int showCommand);
        void SetShowCmd(int showCommand);
        void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder iconPath, int size, out int index);
        void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string iconPath, int index);
        void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string relativePath, uint reserved);
        void Resolve(IntPtr window, uint flags);
        void SetPath([MarshalAs(UnmanagedType.LPWStr)] string file);
    }

    public static class ShellLink
    {
        public static void Write(string path, string target, string workingDirectory, string description, string iconPath)
        {
            IShellLinkW link = (IShellLinkW)new ShellLinkObject();
            try
            {
                link.SetPath(target);
                link.SetWorkingDirectory(workingDirectory);
                if (!String.IsNullOrEmpty(description)) { link.SetDescription(description); }
                if (!String.IsNullOrEmpty(iconPath)) { link.SetIconLocation(iconPath, 0); }
                ((IPersistFile)link).Save(path, true);
            }
            finally
            {
                Marshal.ReleaseComObject(link);
            }
        }

        public static string Target(string path)
        {
            IShellLinkW link = (IShellLinkW)new ShellLinkObject();
            try
            {
                ((IPersistFile)link).Load(path, 0);
                StringBuilder target = new StringBuilder(1024);
                link.GetPath(target, target.Capacity, IntPtr.Zero, 0);
                return target.ToString();
            }
            finally
            {
                Marshal.ReleaseComObject(link);
            }
        }
    }
}
'@

function Test-ShellLink {
    # $true once the class above is ready. Where it cannot be compiled (a locked-down PC),
    # WScript.Shell is used, which is fine for folder names the ANSI code page can hold.
    if ($null -eq $script:ShellLinkReady) {
        try {
            if (-not ('HayateSetup.ShellLink' -as [type])) { Add-Type -TypeDefinition $ShellLinkSource -ErrorAction Stop }
            $script:ShellLinkReady = $true
        } catch {
            Add-LogLine ('   IShellLinkW: ' + $_.Exception.Message)
            $script:ShellLinkReady = $false
        }
    }
    return $script:ShellLinkReady
}

function Get-ShortcutTarget {
    # The program an existing shortcut starts ('' when there is none or it cannot be read).
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return '' }
    try {
        if (Test-ShellLink) { return [string][HayateSetup.ShellLink]::Target($Path) }
        return [string](New-Object -ComObject WScript.Shell).CreateShortcut($Path).TargetPath
    } catch {
        Add-LogLine ('   ' + $_.Exception.Message)
        return ''
    }
}

function New-HayateShortcut {
    param([string]$Folder, [string]$IconPath)
    if (-not $Folder -or -not (Test-Path -LiteralPath $Folder)) { return $false }
    $path = Join-Path $Folder $ShortcutName
    Add-OtherFolder (Get-InstallFolder (Get-ShortcutTarget $path))  # an existing shortcut names the copy it started
    if (Test-ShellLink) {
        [HayateSetup.ShellLink]::Write($path, $Launcher, $RepoRoot, $DisplayName, [string]$IconPath)
    } else {
        $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($path)
        $shortcut.TargetPath = $Launcher
        $shortcut.WorkingDirectory = $RepoRoot
        $shortcut.Description = $DisplayName
        if ($IconPath) { $shortcut.IconLocation = "$IconPath,0" }
        $shortcut.Save()
    }
    return $true
}

function Get-RegistryValue {
    # A value of a registry key, or $null when the key or the value does not exist.
    param([string]$Key, [string]$Name)
    try {
        $item = Get-ItemProperty -LiteralPath $Key -Name $Name -ErrorAction Stop
        return $item.$Name
    } catch {
        return $null
    }
}

function Get-RunCommand {
    # The autostart command exactly as hayate/ui/autostart.py writes it when the launcher exists.
    param([string]$LauncherPath)
    return '"' + $LauncherPath + '" --hidden'
}

function Get-CommandProgram {
    # The program of a command line: the quoted first part, or everything up to the first space.
    param([string]$Command)
    $text = "$Command".Trim()
    if ($text.StartsWith('"')) {
        $end = $text.IndexOf('"', 1)
        if ($end -gt 0) { return $text.Substring(1, $end - 1) }
        return $text.Substring(1)
    }
    $space = $text.IndexOf(' ')
    if ($space -gt 0) { return $text.Substring(0, $space) }
    return $text
}

function Update-RunValue {
    # Autostart is on (the Run value exists): it may still start a copy in an older folder. Point it at
    # this folder's launcher, in the format of hayate/ui/autostart.py.
    $current = Get-RegistryValue $RunKey $RunValueName
    if ($null -eq $current -or "$current".Trim() -eq '') { return }  # autostart is off
    Add-OtherFolder (Get-InstallFolder (Get-CommandProgram $current))
    $command = Get-RunCommand $Launcher
    if ($command.Length -gt $MaxRunCommand) {
        Remove-ItemProperty -LiteralPath $RunKey -Name $RunValueName -ErrorAction SilentlyContinue
        Write-Caution 'このフォルダーの場所が長すぎるため、Windows へのサインイン時の自動起動をオフにしました。短い場所（例: C:\Users\名前\Hayate）に移動すると使えます。'
        return
    }
    if ("$current" -cne $command) {
        New-ItemProperty -LiteralPath $RunKey -Name $RunValueName -Value $command -PropertyType String -Force | Out-Null
        Write-Note 'Windows へのサインイン時の自動起動を、このフォルダーのハヤテに切り替えました。'
    }
}

function Get-ProjectVersion {
    # version = "..." in the [project] table of pyproject.toml ('' when there is none).
    param([string]$Text)
    $inProject = $false
    foreach ($line in ($Text -split "`r?`n")) {
        $trimmed = $line.Trim()
        if ($trimmed.StartsWith('[')) {
            $inProject = $trimmed -match '^\[\s*project\s*\]'
            continue
        }
        if ($inProject -and $trimmed -match '^version\s*=\s*["'']([^"'']+)["'']') { return $Matches[1] }
    }
    return ''
}

function Get-FolderSizeKB {
    param([string]$Path)
    try {
        $bytes = (Get-ChildItem -LiteralPath $Path -Recurse -Force -File -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum
        if ($bytes) { return [int][Math]::Ceiling($bytes / 1024) }
    } catch {
        Add-LogLine ('   ' + $_.Exception.Message)
    }
    return 0
}

function Get-UninstallCommand {
    # The entry's command: this folder's uninstall.bat. When the folder is gone (deleted without uninstalling,
    # or moved), it removes just the entry instead, so that the Uninstall button still clears the list, and
    # says how to remove the rest: the uninstall.bat of any copy (the moved folder, or a new download) also
    # removes the shortcuts and the autostart entry of a copy whose folder is gone, and asks about the data.
    # cmd /c drops the first and the last quote and runs the rest as typed:
    #   if exist "<bat>" ("<bat>") else (echo <message>& echo <the rest>& "<reg.exe>" delete "<this key>" /f >nul& pause)
    # The two texts must hold none of the ASCII characters ( ) & | < > ^ % ! " : cmd would read them as its own
    # syntax. (Full-width （ ） are plain text to cmd.)
    param([string]$UninstallBat)
    $cmd = Join-Path $env:SystemRoot 'System32\cmd.exe'
    $reg = Join-Path $env:SystemRoot 'System32\reg.exe'
    $key = 'HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\Hayate'
    $gone = 'ハヤテのフォルダーが見つからないため、「設定」→「アプリ」の登録だけを削除しました。'
    $rest = 'デスクトップのショートカットなども削除するには、ハヤテのフォルダー（もう一度ダウンロードして展開したものでもかまいません）にある scripts\uninstall.bat を実行してください。'
    return ('"{0}" /d /c "if exist "{1}" ("{1}") else (echo {2}& echo {3}& "{4}" delete "{5}" /f >nul& pause)"' -f $cmd, $UninstallBat, $gone, $rest, $reg, $key)
}

function Register-UninstallEntry {
    # Settings → Apps lists Hayate (per user, no administrator rights), and its Uninstall button runs
    # this folder's uninstall.bat. The newest install owns the entry.
    param([string]$IconPath)
    try {
        Add-OtherFolder (Get-RegistryValue $UninstallKey 'InstallLocation')
        $version = ''
        try {
            $version = Get-ProjectVersion ([System.IO.File]::ReadAllText((Join-Path $RepoRoot 'pyproject.toml'), [System.Text.Encoding]::UTF8))
        } catch {
            Add-LogLine ('   ' + $_.Exception.Message)
        }
        $icon = if ($IconPath) { $IconPath } else { "$Launcher,0" }
        $strings = [ordered]@{
            DisplayName     = $DisplayName
            DisplayVersion  = $version
            InstallLocation = $RepoRoot
            DisplayIcon     = $icon
            UninstallString = (Get-UninstallCommand (Join-Path $PSScriptRoot 'uninstall.bat'))
            InstallDate     = (Get-Date).ToString('yyyyMMdd')
        }
        $numbers = [ordered]@{
            NoModify      = 1
            NoRepair      = 1
            EstimatedSize = (Get-FolderSizeKB $RepoRoot)  # KB
        }
        if (-not (Test-Path -LiteralPath $UninstallKey)) { New-Item -Path $UninstallKey -Force | Out-Null }
        foreach ($name in $strings.Keys) {
            New-ItemProperty -LiteralPath $UninstallKey -Name $name -Value $strings[$name] -PropertyType String -Force | Out-Null
        }
        foreach ($name in $numbers.Keys) {
            New-ItemProperty -LiteralPath $UninstallKey -Name $name -Value $numbers[$name] -PropertyType DWord -Force | Out-Null
        }
        Write-Note "Windows の「設定」→「アプリ」に「$DisplayName」を登録しました。"
    } catch {
        Write-Caution "「設定」→「アプリ」に登録できませんでした: $($_.Exception.Message)"
    }
}

# ---- main --------------------------------------------------------------------

try {
    Start-Log
    Write-Host 'ハヤテ（Hayate）をインストールします。' -ForegroundColor Green
    Write-Note "フォルダー: $RepoRoot"

    # ---- 1. Windows and this folder ------------------------------------------
    Write-Step 'Windows とフォルダーの場所を確認しています'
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
        if ($os.Version.Build -lt 22000) {
            # Windows 10 on ARM emulates only 32-bit x86 apps, not x64 ones.
            Stop-Install 'ARM 版の Windows 10 には対応していません。Windows 11 に更新してから、もう一度 install.bat を実行してください。'
        }
        Write-Note 'ARM 版の Windows のため、Intel / AMD 用（x64）の Python と部品を使います（Windows のエミュレーション機能で動きます）。'
        Write-Caution 'ARM 版 Windows では動作を確認していません。うまく動かない場合があります。'
    }
    if ($os.Version.Build -lt 19041) {
        Write-Caution 'Windows 10 バージョン 2004 より古いため、一部の機能が制限されます。Windows Update をおすすめします。'
    }
    if (Test-OpenedFromArchive $RepoRoot) {
        Stop-Install -Title 'ZIP ファイルの中から直接開かれたため、インストールできません。' -Text $ExtractFirst
    }
    # uv sync --frozen (step 4) installs exactly what uv.lock lists, so it needs that file as well.
    foreach ($requiredFile in @('pyproject.toml', 'uv.lock')) {
        if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot $requiredFile))) {
            Stop-Install "ハヤテのファイルが見つかりません: $(Join-Path $RepoRoot $requiredFile)`n$ExtractFirst"
        }
    }
    $temp = Find-TempFolder $RepoRoot (Get-TempFolder)
    if ($temp) {
        Stop-Install -Title '一時フォルダーの中にあるため、インストールできません。' -Text (
            "このフォルダーは一時フォルダー（$temp）の中にあり、Windows が自動的に削除することがあります。`n" +
            "このフォルダーを $(Get-SuggestedFolder) などに移動してから、移動したあとのフォルダーで scripts\install.bat を実行してください。")
    }
    Confirm-OutsideOneDrive

    # ---- 2. A running Hayate --------------------------------------------------
    Close-RunningHayate

    # ---- 3. uv ----------------------------------------------------------------
    Write-Step 'uv（Python と必要な部品を用意するツール）を確認しています'
    $found = Find-Uv
    if (-not $found) {
        foreach ($old in $script:OldUv) { Write-Note "このPCの uv は古いため使いません: $old" }
        Install-PinnedUv
        $found = Find-Uv
        if (-not $found) {
            # The installer itself succeeded (Install-PinnedUv stops otherwise): this is not a download problem.
            Add-LogLine ('   uv を探した場所: ' + (@(Get-UvPlace) -join ', '))
            Stop-Install ("uv のインストールは終わりましたが、uv が見つかりませんでした。`n" +
                "この画面を閉じて、もう一度 install.bat を実行してください。それでも同じ表示になる場合は、PC を再起動してからお試しください。") -ShowLog
        }
    }
    $script:Uv = $found.Path
    Write-Note ('uv: {0}（バージョン {1}）' -f $found.Path, $found.Version)

    # ---- 4. Python environment -----------------------------------------------
    Write-Step '必要な部品をダウンロードしています（数分かかることがあります）'
    Set-UvEnvironment
    $python = Get-PythonRequest (Get-PythonVersion)
    $voice = -not $NoVoice
    $synced = $false
    Push-Location -LiteralPath $RepoRoot
    try {
        # --frozen: exactly the versions in uv.lock, never resolved again on the user's PC. (The CI runs
        # uv sync --locked, which fails when uv.lock no longer matches pyproject.toml.)
        if ($voice) {
            $arguments = @('sync', '--frozen', '--python', $python, '--extra', 'voice')
            Write-Note ('実行: uv ' + ($arguments -join ' '))
            $synced = Invoke-Logged $script:Uv $arguments
            if (-not $synced) {
                $kind = Get-FailureKind $script:ToolLines
                if ($kind -ne 'other') { Stop-UvFailure $kind }  # a sync without voice would stop the same way
                Write-Caution '音声入力用の部品を入れられませんでした。音声入力なしで続けます。'
                $voice = $false
            }
        }
        if (-not $synced) {
            $arguments = @('sync', '--frozen', '--python', $python)
            Write-Note ('実行: uv ' + ($arguments -join ' '))
            $synced = Invoke-Logged $script:Uv $arguments
            if (-not $synced) { Stop-UvFailure (Get-FailureKind $script:ToolLines) }
        }
    } finally {
        Pop-Location
    }
    if (-not (Test-Path -LiteralPath $VenvPython) -or -not (Test-Path -LiteralPath $Launcher)) {
        Stop-Install "Python 環境を作成できませんでした（$Launcher が見つかりません）。もう一度 install.bat を実行してください。" -ShowLog
    }
    if (-not (Test-Path -LiteralPath $BundledClaude)) {
        Stop-Install ("ハヤテが使う Claude Code の本体（claude.exe）が入っていません。`n" +
            "ウイルス対策ソフトが隔離（削除）していないか確認してから、もう一度 install.bat を実行してください。`n" +
            "確認した場所: $BundledClaude") -ShowLog
    }
    if (-not (Invoke-Tool $VenvPython @('-m', 'hayate', '--version'))) {
        Stop-Install 'インストールしたハヤテを起動できませんでした。もう一度 install.bat を実行してください。' -ShowLog
    }

    # ---- 5. Shortcuts, autostart and Settings → Apps ---------------------------
    Write-Step 'ショートカットと Windows への登録をしています'
    $iconPath = New-HayateIcon
    if (-not $NoShortcuts) {
        $made = @()
        $places = @(
            @{ Name = 'デスクトップ'; Folder = [Environment]::GetFolderPath('Desktop') },
            @{ Name = 'スタートメニュー'; Folder = [Environment]::GetFolderPath('Programs') }
        )
        foreach ($place in $places) {
            try {
                if (New-HayateShortcut $place.Folder $iconPath) { $made += $place.Name }
            } catch {
                Write-Caution "$($place.Name)のショートカットを作成できませんでした: $($_.Exception.Message)"
            }
        }
        if ($made.Count -gt 0) {
            Write-Note ('作成しました: ' + ($made -join '、') + ' の「Hayate」')
        } else {
            Write-Caution 'ショートカットがないため、scripts フォルダーの Hayate.bat をダブルクリックして起動してください。'
        }
    }
    try {
        Update-RunValue
    } catch {
        Write-Caution "自動起動の設定を更新できませんでした: $($_.Exception.Message)"
    }
    Register-UninstallEntry $iconPath

    # ---- Done ---------------------------------------------------------------
    Add-LogLine 'インストールが完了しました。'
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
    Write-Host 'フォルダーについて:'
    Write-Host '  ・このフォルダーを移動したり名前を変えたりすると、ショートカットから起動できなくなります。'
    Write-Host '    そのときは、移動したあとのフォルダーで scripts\install.bat をもう一度実行すると直ります。'
    # Earlier copies that still exist. One that holds this folder (the new ZIP extracted into the old folder)
    # must not be deleted as a whole: this installation would go with it.
    $earlier = @($script:OtherFolders | Where-Object { Test-HayateFolder $_ })
    $holders = @(Get-HoldingHayateFolder $RepoRoot)
    $oldFolders = @($earlier | Where-Object { -not (Test-PathUnder $RepoRoot $_) })
    if ($oldFolders.Count -gt 0) {
        Write-Host '  ・以前のハヤテのフォルダーは、もう使われていません。フォルダーごと削除してかまいません'
        Write-Host '    （設定と音声モデルは別の場所にあるので、そのまま引き継がれます）:'
        foreach ($folder in $oldFolders) { Write-Host "      $folder" }
    }
    foreach ($folder in $holders) {
        Write-Host "  ・このフォルダーは、以前のハヤテのフォルダー（$folder）の中にあります。"
        Write-Host '    以前のフォルダーを削除すると、今回入れたハヤテも消えてしまうため、フォルダーごとは削除しないでください。'
        Write-Host "    片付ける場合は、このフォルダーを外（例: $(Get-SuggestedFolder)）に移動し、移動したあとのフォルダーで"
        Write-Host '    scripts\install.bat をもう一度実行してから、以前のフォルダーを削除してください。'
    }
    if ($oldFolders.Count -eq 0 -and $holders.Count -eq 0) {
        Write-Host '  ・新しい版を別のフォルダーに入れて更新した場合、前のフォルダーはもう使われません。'
        Write-Host '    フォルダーごと削除してかまいません（設定と音声モデルは、そのまま引き継がれます）。'
    }
    Write-Host "  ・アンインストールは、Windows の「設定」→「アプリ」の一覧にある「$DisplayName」からできます。"
    Write-Host ''
    Write-Host 'うまく動かないときは、パネルの歯車 → 「情報」 → 「動作チェック」をお試しください。'
    exit 0
} catch {
    Stop-Install ('エラー: ' + $_.Exception.Message) -ShowLog
}
