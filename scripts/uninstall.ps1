#Requires -Version 5.1
<#
.SYNOPSIS
    Hayate (ハヤテ) のショートカット・自動起動・「設定」→「アプリ」の登録を削除します。

.DESCRIPTION
    管理者権限は不要です。ハヤテのフォルダー自体は削除しません。このあと手動で削除できます。
    ショートカット・自動起動・「設定」→「アプリ」の登録は、このフォルダーのハヤテを指しているものだけを削除します
    （別のフォルダーに入れた新しい版のものは残します）。
    設定・ログ・音声モデル（%LOCALAPPDATA%\Hayate）も削除するかは、途中で尋ねます。
    尋ねずに削除するには、uninstall.bat -RemoveData と実行します。
    実行方法: 同じフォルダーの uninstall.bat をダブルクリックします。

.PARAMETER RemoveData
    設定・ログ・音声モデル（%LOCALAPPDATA%\Hayate）も、尋ねずに削除します。

.PARAMETER NoPause
    終了時にキー入力を待ちません。
#>
# Not an advanced script ([CmdletBinding()]): it reads $input below, and Windows PowerShell hands the lines
# of a redirected standard input to such a script as pipeline input, which an advanced script could not
# bind to any parameter (the lines would be dropped with an error). So an unknown argument does not stop
# it by itself: it lands in $args, which the main part checks before anything is changed.
param(
    [switch]$RemoveData,
    [switch]$NoPause
)

# Answers given on standard input (a pipe, or a file in a test). A -File script that uses $input gets the
# lines of a redirected standard input as its pipeline input, one at a time as they come. Read-Answer takes
# the next one only when it asks: reading them all here would wait for the end of the input (for a pipe
# nobody closes, for ever) before anything is shown. A host that leaves the stream to the script gives no
# lines here; Read-Answer then reads [Console]::In.
$script:PipedInput = $input

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPrefix = (Join-Path $RepoRoot '.venv').TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
$ShortcutName = 'Hayate.lnk'
$RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$RunValue = 'Hayate'
$MaxRunCommand = 260  # as in hayate/ui/autostart.py: Windows ignores longer Run commands
$UninstallKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Hayate'
$DataDir = $null
if ($env:LOCALAPPDATA) { $DataDir = Join-Path $env:LOCALAPPDATA 'Hayate' }
$script:OtherFolders = @()

function Write-Note {
    param([string]$Text)
    Write-Host "   $Text"
}

function Read-Answer {
    # A line the user typed, or the next line of standard input when the answer comes from a file or a
    # pipe (echo y| uninstall.bat): an answer given that way never reached Read-Host of Windows
    # PowerShell, which reads the console. $null when there is nothing to read.
    param([string]$Prompt)
    try {
        if ([Console]::IsInputRedirected) {
            Write-Host "${Prompt}: " -NoNewline
            $piped = $script:PipedInput
            if ($piped -is [System.Collections.IEnumerator] -and $piped.MoveNext()) {
                $line = [string]$piped.Current
            } else {
                $line = [Console]::In.ReadLine()
            }
            Write-Host "$line"
            return $line
        }
        return Read-Host $Prompt
    } catch {
        return $null
    }
}

function Wait-BeforeClosing {
    if ($NoPause) { return }
    try {
        Write-Host ''
        Read-Host 'Enter キーを押すと閉じます' | Out-Null
    } catch { }
}

# ---- paths (the same helpers as in install.ps1) -------------------------------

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
    # Remembers another Hayate folder (a newer copy), to name at the end.
    param([string]$Folder)
    if (-not $Folder -or (Test-SamePath $Folder $RepoRoot)) { return }
    foreach ($known in $script:OtherFolders) {
        if (Test-SamePath $known $Folder) { return }
    }
    $script:OtherFolders += (ConvertTo-PlainPath $Folder)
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

function Get-ShortcutTarget {
    # The program a shortcut starts ($null when it cannot be read). Read through the shell first:
    # WScript.Shell gives the path in the ANSI code page, which loses a folder name the code page
    # cannot hold (Japanese on a Windows set to another language).
    param([string]$Path)
    try {
        $folder = (New-Object -ComObject Shell.Application).Namespace([System.IO.Path]::GetDirectoryName($Path))
        $item = if ($folder) { $folder.ParseName([System.IO.Path]::GetFileName($Path)) } else { $null }
        if ($item -and $item.IsLink) { return [string]$item.GetLink.Path }
    } catch { }
    try {
        $shell = New-Object -ComObject WScript.Shell
        return [string]$shell.CreateShortcut($Path).TargetPath
    } catch {
        return $null
    }
}

# ---- whose is it? -------------------------------------------------------------

function Test-FolderGone {
    # Is the copy of Hayate that was in $Folder gone (the folder deleted or moved without its uninstaller)?
    # Not when its drive cannot be reached now (a USB drive or a network share): it may come back.
    param([string]$Folder)
    if (-not $Folder) { return $false }
    $plain = ConvertTo-PlainPath $Folder
    $root = $null
    if ($plain -match '^([A-Za-z]:)(\\|$)') { $root = $Matches[1] + '\' }
    elseif ($plain -match '^(\\\\[^\\]+\\[^\\]+)') { $root = $Matches[1] + '\' }
    if ($root -and -not (Test-Path -LiteralPath $root)) { return $false }
    return -not (Test-HayateFolder $Folder)
}

function Get-ProgramVerdict {
    # Whose program does a shortcut or the Run value start?
    #   'mine'  this folder's Hayate (exactly this folder: not a copy extracted inside it);
    #   'gone'  a Hayate whose folder no longer exists, so nothing can start it any more;
    #   'other' another copy of Hayate, or something else.
    param([string]$Program)
    $folder = Get-InstallFolder $Program
    if (-not $folder) {
        if (Test-PathUnder $Program $RepoRoot) { return 'mine' }  # not in an environment (never made by install.ps1)
        return 'other'
    }
    if (Test-SamePath $folder $RepoRoot) { return 'mine' }
    $isHayate = (ConvertTo-PlainPath $Program) -match '(?i)\\(hayatew?|pythonw?)\.exe$'
    if ($isHayate -and -not (Test-Path -LiteralPath $Program) -and (Test-FolderGone $folder)) { return 'gone' }
    return 'other'
}

function Get-OtherLauncher {
    # The launcher of another installed copy of Hayate, to start at sign-in in place of this one ($null when
    # there is none): the copy the Settings → Apps entry names (the one installed last), else one that a
    # shortcut names. Its folder must still hold Hayate and its environment.
    param([string[]]$Folders)
    foreach ($folder in @($Folders)) {
        if (-not $folder -or (Test-SamePath $folder $RepoRoot) -or -not (Test-HayateFolder $folder)) { continue }
        $launcher = $null
        try { $launcher = Join-Path (ConvertTo-PlainPath $folder) '.venv\Scripts\hayatew.exe' -ErrorAction Stop } catch { continue }
        if (Test-Path -LiteralPath $launcher -PathType Leaf) { return $launcher }
    }
    return $null
}

function Remove-RunValue {
    # The autostart Run value, when it starts this folder's Hayate or one whose folder is gone. Autostart was
    # on: with another copy installed it goes to that copy (this one may have taken it over when it was
    # started once after an update; deleted, nothing would bring it back), else it is deleted. A value that
    # starts another copy stays.
    param([string]$GoneNote)
    $command = Get-RegistryValue $RunKey $RunValue
    if ($null -eq $command -or "$command".Trim() -eq '') { return }
    $program = Get-CommandProgram $command
    $verdict = Get-ProgramVerdict $program
    if ($verdict -ne 'mine' -and $verdict -ne 'gone') {
        Add-OtherFolder (Get-InstallFolder $program)
        Write-Note '自動起動の設定は、別のフォルダーのハヤテを指しているため、残しました。'
        return
    }
    $entryFolder = [string](Get-RegistryValue $UninstallKey 'InstallLocation')
    $launcher = Get-OtherLauncher (@($entryFolder) + $script:OtherFolders)
    $replacement = $null
    if ($launcher) { $replacement = '"' + $launcher + '" --hidden' }  # as hayate/ui/autostart.py writes it
    if ($replacement -and $replacement.Length -le $MaxRunCommand) {
        New-ItemProperty -LiteralPath $RunKey -Name $RunValue -Value $replacement -PropertyType String -Force | Out-Null
        $otherFolder = Get-InstallFolder $launcher
        Add-OtherFolder $otherFolder
        Write-Note "自動起動の設定を、別のフォルダーのハヤテに切り替えました: $otherFolder"
        return
    }
    Remove-ItemProperty -LiteralPath $RunKey -Name $RunValue
    if ($verdict -eq 'gone') { Write-Note "自動起動の設定を削除しました$($GoneNote)。" } else { Write-Note '自動起動の設定を削除しました。' }
}

function Get-UninstallBat {
    # The uninstall.bat that the command of a Settings → Apps entry runs ('' when it names none).
    param([string]$Command)
    if ("$Command".Replace('/', '\') -match '(?i)"([^"]*\\scripts\\uninstall\.bat)"') { return $Matches[1] }
    return ''
}

function Get-InnerHayateFolder {
    # Copies of Hayate inside this folder (a newer ZIP extracted into it): the ones found through a shortcut,
    # the Run value or the entry, and any up to two levels down. Deleting this folder would delete them too.
    param([string[]]$Known)
    $found = @()
    foreach ($folder in @($Known)) {
        if ($folder -and (Test-PathUnder $folder $RepoRoot) -and -not (Test-SamePath $folder $RepoRoot)) { $found += $folder }
    }
    try {
        foreach ($child in @(Get-ChildItem -LiteralPath $RepoRoot -Directory -ErrorAction Stop)) {
            if (@('.venv', '.git') -contains $child.Name) { continue }
            if (Test-HayateFolder $child.FullName) {
                $found += $child.FullName
                continue
            }
            foreach ($grandchild in @(Get-ChildItem -LiteralPath $child.FullName -Directory -ErrorAction SilentlyContinue)) {
                if (Test-HayateFolder $grandchild.FullName) { $found += $grandchild.FullName }
            }
        }
    } catch { }
    $unique = @()
    foreach ($folder in $found) {
        if (@($unique | Where-Object { Test-SamePath $_ $folder }).Count -eq 0) { $unique += (ConvertTo-PlainPath $folder) }
    }
    return $unique
}

# ---- a running Hayate (the same helpers as in install.ps1) --------------------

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

# ---- main --------------------------------------------------------------------

$exitCode = 0
if ($args.Count -gt 0) {
    # A typo (-RemoveDta) or uninstall.bat /? must not run the uninstall.
    Write-Host ('次の指定は使えません: ' + ($args -join ' ')) -ForegroundColor Red
    Write-Host '使えるのは -RemoveData（設定・ログ・音声モデルも尋ねずに削除します）と -NoPause だけです。何も削除していません。'
    Wait-BeforeClosing
    exit 2
}
try {
    Write-Host 'ハヤテ（Hayate）のショートカット・自動起動・「設定」→「アプリ」の登録を削除します。' -ForegroundColor Green

    # This folder's Hayate would keep its files open and put the autostart entry back.
    $hayate = @(Get-HayateProcess)
    $mine = @($hayate | Where-Object { Test-SamePath $_.Folder $RepoRoot })
    $fromVenv = @(Get-Process -ErrorAction SilentlyContinue | Where-Object {
        $path = $null
        try { $path = $_.Path } catch { }  # processes of other users cannot be read
        $path -and $path.StartsWith($VenvPrefix, [System.StringComparison]::OrdinalIgnoreCase)
    })
    if ($mine.Count -gt 0 -or $fromVenv.Count -gt 0) {
        Write-Host ''
        Write-Host 'ハヤテが起動中です。先に終了してください。' -ForegroundColor Red
        Write-Host '（画面右下の通知領域のアイコンを右クリック →「終了」。アイコンが見えないときは「^」を押すと表示されます）' -ForegroundColor Red
        Wait-BeforeClosing
        exit 1
    }
    $othersRunning = @($hayate | Where-Object { -not (Test-SamePath $_.Folder $RepoRoot) })

    # Only what belongs to this folder's Hayate goes, and what belongs to a copy whose folder is gone. After
    # an update into a new folder (also one extracted inside this folder), the new copy's shortcuts,
    # autostart entry and Settings → Apps entry stay.
    $goneNote = '（指していたハヤテのフォルダーは、もうありません）'
    foreach ($folder in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))) {
        if (-not $folder) { continue }
        $shortcut = Join-Path $folder $ShortcutName
        if (-not (Test-Path -LiteralPath $shortcut)) { continue }
        $target = Get-ShortcutTarget $shortcut
        $verdict = Get-ProgramVerdict $target
        if ($verdict -eq 'mine' -or $verdict -eq 'gone') {
            Remove-Item -LiteralPath $shortcut -Force
            if ($verdict -eq 'gone') { Write-Note "削除しました$($goneNote): $shortcut" } else { Write-Note "削除しました: $shortcut" }
        } elseif (-not $target) {
            Write-Note "指している先を確認できないため、残しました: $shortcut"
        } else {
            Add-OtherFolder (Get-InstallFolder $target)
            Write-Note "別のフォルダーのハヤテを指しているため、残しました: $shortcut"
        }
    }

    Remove-RunValue -GoneNote $goneNote

    if (Test-Path -LiteralPath $UninstallKey) {
        $location = [string](Get-RegistryValue $UninstallKey 'InstallLocation')
        $bat = Get-UninstallBat ([string](Get-RegistryValue $UninstallKey 'UninstallString'))
        $owner = $location
        if (-not $owner -and $bat -match '(?i)^(.+)\\scripts\\uninstall\.bat$') { $owner = $Matches[1] }
        $batThere = $bat -and (Test-Path -LiteralPath $bat)
        if ((Test-SamePath $location $RepoRoot) -or (Test-SamePath $bat (Join-Path $PSScriptRoot 'uninstall.bat'))) {
            Remove-Item -LiteralPath $UninstallKey -Recurse -Force
            Write-Note 'Windows の「設定」→「アプリ」から登録を削除しました。'
        } elseif ($owner -and -not $batThere -and (Test-FolderGone $owner)) {
            Remove-Item -LiteralPath $UninstallKey -Recurse -Force
            Write-Note "Windows の「設定」→「アプリ」から登録を削除しました$($goneNote)。"
        } else {
            Add-OtherFolder $owner
            Write-Note '「設定」→「アプリ」の登録は、別のフォルダーのハヤテを指しているため、残しました。'
        }
    }

    $others = @($script:OtherFolders | Where-Object { Test-Path -LiteralPath $_ })
    if ($DataDir -and (Test-Path -LiteralPath $DataDir)) {
        if ($othersRunning.Count -gt 0) {
            # Its files are open; deleting would stop halfway and take settings from the running copy.
            Write-Host ''
            Write-Note "別のフォルダーのハヤテが起動中のため、設定・ログ・音声モデルは残してあります: $DataDir"
        } else {
            $removeData = [bool]$RemoveData
            if (-not $removeData) {
                Write-Host ''
                Write-Host "設定・ログ・音声モデルが残っています: $DataDir"
                if ($others.Count -gt 0) {
                    Write-Host ('これは別のフォルダーのハヤテ（' + ($others -join '、') + '）と共通です。削除すると、そちらの設定も消えます。')
                }
                Write-Host 'これも削除する場合は y を入力して Enter キーを、残す場合は Enter キーだけを押してください。'
                $answer = Read-Answer '削除しますか？ (y/N)'  # nothing to read: keep the data
                $removeData = "$answer".Trim() -match '^[yｙ]'  # -match ignores case; ｙ: the input method may be on
            }
            if ($removeData) {
                Remove-Item -LiteralPath $DataDir -Recurse -Force
                Write-Note "設定・ログ・音声モデルを削除しました: $DataDir"
            } else {
                Write-Note "設定・ログ・音声モデルは残してあります: $DataDir"
            }
        }
    }

    Write-Host ''
    Write-Host '完了しました。' -ForegroundColor Green
    $inner = @(Get-InnerHayateFolder $others)
    if ($inner.Count -gt 0) {
        Write-Note ('このフォルダーの中に、別のハヤテのフォルダーがあります: ' + ($inner -join '、'))
        Write-Note "このフォルダー（$RepoRoot）を削除すると、そちらのハヤテも消えてしまいます。"
        Write-Note '削除する場合は、先に中のフォルダーを外に移動し、移動したあとのフォルダーで scripts\install.bat をもう一度実行してください（ショートカットなどが直ります）。'
    } else {
        Write-Note "ハヤテのフォルダーは、このあと削除してかまいません: $RepoRoot"
    }
    if ($others.Count -gt 0) {
        Write-Note ('別のフォルダーのハヤテは、そのまま使えます: ' + ($others -join '、'))
    }
    Write-Note 'Claude のサインイン情報と uv は、ほかのアプリでも使われるため残してあります。'
} catch {
    Write-Host ''
    Write-Host ('エラー: ' + $_.Exception.Message) -ForegroundColor Red
    $exitCode = 1
}
Wait-BeforeClosing
exit $exitCode
