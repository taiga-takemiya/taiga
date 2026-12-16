#Requires -Version 5.1
<#
.SYNOPSIS
    CI only: installs Hayate the way a home PC does, then checks what the installer and the
    uninstaller leave behind (the "install" job of .github/workflows/windows.yml).

.DESCRIPTION
    One phase per workflow step. Each phase appends OK: / FAILED: / NOTE: lines to
    install-checks.txt, which annotate.py --checks turns into the job summary. A phase exits 0 when
    it ran to its end (its findings are in that file) and 1 only when it could not go on.

      prepare        The repository as GitHub's "Download ZIP" (git archive, line ends as stored),
                     marked as downloaded from the internet (Zone.Identifier stream, ZoneId=3), and
                     extracted, every file marked, into two folders whose paths have Japanese
                     characters and spaces:
                       %USERPROFILE%\デスクトップ テスト\ハヤテ\taiga-main      (the first install)
                       %USERPROFILE%\デスクトップ テスト\ハヤテ (1)\taiga-main  (an update, downloaded again)
      install        scripts\install.bat of the first folder, started as a double-click starts it,
                     without PYTHONUTF8 / PYTHONIOENCODING and without a uv on PATH, answers from NUL.
                     Then: both shortcuts point into the folder, the Settings → Apps entry, the
                     installed launcher (--version, then --selftest with its result printed), the
                     bundled claude.exe, uv's own Python, the log file, and no program left running.
                     The self-test must run to its end with Claude Code found; of its checks only the
                     sign-in may fail (nobody signs in here).
      update         Autostart turned on from the first folder (as the app's setting writes it), then
                     install.bat of the second folder: the shortcuts, the entry and the Run value move
                     to the second folder, and its last message lists the first folder as no longer used.
      uninstall-old  The first folder started once after the update takes autostart over (as its app
                     does at start); then its uninstall.bat, answered with Enter (keep the settings):
                     what points to the second folder, and the data folder, stay, and autostart goes
                     back to the second folder.
      uninstall      The command of the Settings → Apps entry, answered with "y" on standard input:
                     the entry, both shortcuts, the Run value and the data folder are gone. Notes first
                     which step of the uninstaller's chain an answer given that way reaches.

    Saved as UTF-8 with a BOM: Windows PowerShell 5.1 reads a file without one as ANSI (code page
    1252 on the runners), which would garble the Japanese text.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .github\scripts\home_install.ps1 -Phase prepare
#>
[CmdletBinding()]
param(
    [string]$Phase = '',
    [string]$OutDir = '',
    [string]$Source = '',
    [int]$InstallMinutes = 12  # the workflow step allows 15
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Set-StrictMode -Version 2.0

if (-not $OutDir) { $OutDir = (Get-Location).Path }
if (-not $Source) { $Source = (Get-Location).Path }
$OutDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutDir)
$Source = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Source)

$Phases = @('prepare', 'install', 'update', 'uninstall-old', 'uninstall')
$Utf8 = New-Object System.Text.UTF8Encoding($false)
$UserFolder = $env:USERPROFILE
if (-not $UserFolder) { $UserFolder = [Environment]::GetFolderPath('UserProfile') }
$LocalFolder = $env:LOCALAPPDATA
if (-not $LocalFolder) { $LocalFolder = [Environment]::GetFolderPath('LocalApplicationData') }

$Downloads = Join-Path $UserFolder 'Downloads'
$TestFolder = Join-Path $UserFolder 'デスクトップ テスト'
$FirstRoot = Join-Path (Join-Path $TestFolder 'ハヤテ') 'taiga-main'
$SecondRoot = Join-Path (Join-Path $TestFolder 'ハヤテ (1)') 'taiga-main'
$DataDir = Join-Path $LocalFolder 'Hayate'

# What the installer promises (spec, I1: wi-01 and wi-06).
$DisplayName = 'ハヤテ（Hayate）'
$UninstallKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Hayate'
$RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$RunValueName = 'Hayate'
$ShortcutName = 'Hayate.lnk'
# The self-test's report (hayate/ui/shell_strings.py): its title (SELFTEST_TITLE), the line it prints when
# it could not run its checks (SELFTEST_CRASHED, before ": <error>"), the marks of a passed check, a failed
# one and a warning (SELFTEST_MARK: ✓ ✗ !), the name of its Claude Code check (CHECK_CLI), and the one
# failure that every CI machine has, as nobody signs in here (CHECK_LOGIN with DETAIL_LOGIN_NONE).
$SelfTestTitle = 'ハヤテ 動作チェック'
$SelfTestCrashed = 'チェック中にエラーが発生しました'
# (Compared with StringComparison.Ordinal: a culture-aware StartsWith may pass over such symbols.)
$OkMark = [string][char]0x2713
$FailMark = [string][char]0x2717
$WarnMark = '!'
$CliCheckName = 'Claude Code'
$SignInCheckName = 'サインイン'
$NotSignedIn = 'サインインしていません'

# ---- results ---------------------------------------------------------------------

function Add-CheckLine {
    param([string]$Kind, [string]$Text)
    $flat = (@("$Text" -split "`r?`n") | Where-Object { $_.Trim() }) -join ' | '
    $line = '{0}: [{1}] {2}' -f $Kind, $Phase, $flat
    [System.IO.File]::AppendAllText((Join-Path $OutDir 'install-checks.txt'), $line + "`n", $Utf8)
    Write-Host $line
}

function Write-Ok {
    param([string]$Text)
    Add-CheckLine 'OK' $Text
}

function Write-Failed {
    param([string]$Text)
    Add-CheckLine 'FAILED' $Text
}

function Write-Note {
    param([string]$Text)
    Add-CheckLine 'NOTE' $Text
}

function Write-Check {
    # OK when $Passed is true; otherwise FAILED, with $Why after the text.
    param($Passed, [string]$Text, [string]$Why = '')
    if ($Passed) {
        Write-Ok $Text
    } elseif ($Why) {
        Write-Failed ('{0} ({1})' -f $Text, $Why)
    } else {
        Write-Failed $Text
    }
}

function Get-Brief {
    # Output on one line, its end when it is long.
    param([string]$Text, [int]$Limit = 400)
    $flat = (@("$Text" -split "`r?`n") | ForEach-Object { $_.Trim() } | Where-Object { $_ }) -join ' | '
    if ($flat.Length -gt $Limit) { $flat = '...' + $flat.Substring($flat.Length - ($Limit - 3)) }
    return $flat
}

function Read-TextFile {
    # A text file as UTF-8 (a BOM is dropped), trimmed; '' when it cannot be read.
    param([string]$Path)
    try {
        return [System.IO.File]::ReadAllText($Path, $Utf8).Trim()
    } catch {
        return ''
    }
}

function Get-LogTail {
    param([string]$Path, [int]$Count = 3)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return '(no output file)' }
    $lines = @((Read-TextFile $Path) -split "`r?`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    if ($lines.Count -eq 0) { return '(no output)' }
    return (@($lines | Select-Object -Last $Count) -join ' | ')
}

# ---- paths -----------------------------------------------------------------------

function ConvertTo-PlainPath {
    # For comparing: backslashes, no quotes, no trailing separator (Windows ignores case).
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

function Get-IconFile {
    # The file of a DisplayIcon value: "C:\x\a.exe",0 / C:\x\a.exe,0 / C:\x\a.ico -> the path.
    param([string]$Value)
    $text = "$Value".Trim()
    if ($text -match '^"([^"]*)"') { return $Matches[1] }
    if ($text -match '^(.*?),\s*-?\d+$') { return $Matches[1].Trim() }
    return $text
}

function Get-ProjectVersion {
    # version = "..." in the [project] table of pyproject.toml ('' when there is none).
    param([string]$PyProject)
    $inProject = $false
    foreach ($line in @((Read-TextFile $PyProject) -split "`r?`n")) {
        $text = $line.Trim()
        if ($text.StartsWith('[')) {
            $inProject = ($text -match '^\[\s*project\s*\]')
            continue
        }
        if ($inProject -and $text -match '^version\s*=\s*["'']([^"'']+)["'']') { return $Matches[1] }
    }
    return ''
}

function Get-PathWithoutUv {
    # The PATH entries without the folders that hold a uv.exe: a home PC has no uv before the installer.
    param([string]$PathText)
    $kept = @()
    $hidden = @()
    foreach ($entry in @("$PathText" -split ';')) {
        if (-not $entry.Trim()) { continue }
        $hasUv = $false
        try { $hasUv = [System.IO.File]::Exists([System.IO.Path]::Combine($entry.Trim().Trim('"'), 'uv.exe')) } catch { }
        if ($hasUv) { $hidden += $entry } else { $kept += $entry }
    }
    return [pscustomobject]@{ Path = ($kept -join ';'); Hidden = $hidden }
}

# ---- the self-test report --------------------------------------------------------

function Get-SelfTestLine {
    # The report line of one check ("<mark> <name>: <detail>"), or '' when it is not there. The first one is
    # the check's own line: the advice at the end repeats the failed checks with what to do.
    param([string]$Text, [string]$Name)
    foreach ($line in @("$Text" -split "`r?`n")) {
        if ($line -match ('^\s*\S+\s+' + [regex]::Escape($Name) + ':')) { return $line.Trim() }
    }
    return ''
}

function Get-SelfTestMarked {
    # The names of the checks marked with $Mark, once each (the advice at the end lists them again).
    param([string]$Text, [string]$Mark)
    $names = @()
    foreach ($line in @("$Text" -split "`r?`n")) {
        if ($line -match ('^\s*' + [regex]::Escape($Mark) + '\s+([^:]+?)\s*(:|$)')) { $names += $Matches[1].Trim() }
    }
    return @($names | Select-Object -Unique)
}

function Get-SelfTestFailure {
    # The names of the checks marked as failed.
    param([string]$Text)
    return @(Get-SelfTestMarked $Text $FailMark)
}

function Get-TracebackEnd {
    # The line that ends the last Python traceback in $Text: the exception (the first line after
    # "Traceback (most recent call last):" that is not indented).
    param([string]$Text)
    $lines = @("$Text" -split "`r?`n")
    $start = -1
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i].Contains('Traceback (most recent call last)')) { $start = $i }
    }
    if ($start -lt 0) { return '' }
    for ($i = $start + 1; $i -lt $lines.Count; $i++) {
        if ($lines[$i].Trim() -and $lines[$i] -notmatch '^\s') { return $lines[$i].Trim() }
    }
    return (Get-Brief (@($lines | Select-Object -Skip $start) -join "`n") 200)
}

function Test-SelfTestReport {
    # Judges the output of the self-test on this machine, where nobody has signed in. It must run to its end
    # and print its report, with the bundled Claude Code found and telling its version. Exit code 1 means
    # that a check failed: that must be the sign-in alone, so every other check marked failed is FAILED.
    param([string]$Text, $ExitCode, [string]$Used)
    $text = "$Text"
    $lines = @($text -split "`r?`n")
    $problems = @()
    if ($text.Contains('Traceback (most recent call last)')) {
        $problems += ('a Python error: {0}' -f (Get-TracebackEnd $text))
    }
    $crashed = @($lines | Where-Object { $_.Contains($SelfTestCrashed) } | Select-Object -First 1)
    if ($crashed.Count -gt 0) { $problems += ('it could not run its checks: {0}' -f $crashed[0].Trim()) }
    if ($ExitCode -ne 0 -and $ExitCode -ne 1) {
        $problems += ('exit code {0}, where 0 (no check failed) or 1 (a check failed) is expected' -f $ExitCode)
    }
    $titled = @($lines | Where-Object { $_.Trim() -ceq $SelfTestTitle }).Count -gt 0
    $cli = ''
    if (-not $titled) {
        $problems += ('it printed no report (no line "{0}")' -f $SelfTestTitle)
    } else {
        $cli = Get-SelfTestLine $text $CliCheckName
        if (-not $cli) { $problems += ('its report has no "{0}" line (did its wording change?)' -f $CliCheckName) }
    }
    $ran = '{0} --selftest, exit code {1}' -f $Used, $ExitCode
    if ($problems.Count -eq 0) {
        Write-Ok ('the self-test ran to its end and printed its report ({0})' -f $ran)
    } else {
        Write-Failed ('the self-test did not run to its end ({0}): {1}' -f $ran, ($problems -join '; '))
    }
    if ($cli) {
        if (-not $cli.StartsWith($OkMark, [System.StringComparison]::Ordinal)) {
            Write-Failed ('self-test: the bundled Claude Code was not found: {0}' -f $cli)
        } elseif ($cli -notmatch '\d+\.\d+') {
            Write-Failed ('self-test: the bundled Claude Code did not tell its version (claude --version printed nothing in 15 s): {0}' -f $cli)
        } else {
            Write-Ok ('self-test: the bundled Claude Code starts from this folder: {0}' -f $cli)
            # Asked through the same claude.exe: on a machine where nobody signed in, it says so.
            $signIn = Get-SelfTestLine $text $SignInCheckName
            if ($signIn.StartsWith($FailMark, [System.StringComparison]::Ordinal) -and $signIn.Contains($NotSignedIn)) {
                Write-Note ('self-test: {0} (as expected: nobody signs in on this machine; the exit code 1 comes from this check)' -f $signIn)
            } elseif ($signIn.StartsWith($OkMark, [System.StringComparison]::Ordinal)) {
                Write-Note ('self-test: {0}' -f $signIn)
            } elseif ($signIn) {
                Write-Failed ('self-test: the sign-in check did not get its answer from the bundled Claude Code (it says "{0}" where nobody signed in): {1}' -f $NotSignedIn, $signIn)
            } else {
                Write-Failed ('self-test: the report has no "{0}" line (did its wording change?)' -f $SignInCheckName)
            }
        }
    }
    $failed = @(Get-SelfTestMarked $text $FailMark)
    foreach ($name in $failed) {
        if ($name -eq $CliCheckName -or $name -eq $SignInCheckName) { continue }  # judged above
        $line = Get-SelfTestLine $text $name
        if (-not $line) { $line = $FailMark + ' ' + $name }
        Write-Failed ('self-test: a check failed on this machine: {0}' -f $line)
    }
    $warned = @(Get-SelfTestMarked $text $WarnMark)
    $failedText = 'none'
    if ($failed.Count -gt 0) { $failedText = $failed -join ', ' }
    $warnedText = 'none'
    if ($warned.Count -gt 0) { $warnedText = $warned -join ', ' }
    Write-Note ('self-test report (in full in the job summary): marked {0}: {1}; marked {2}: {3}' -f $FailMark, $failedText, $WarnMark, $warnedText)
}

# ---- Windows: registry, shortcuts, processes ---------------------------------------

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

function Test-RegistryKey {
    param([string]$Key)
    return (Test-Path -LiteralPath $Key)
}

function Get-ShortcutFolder {
    return @(
        [pscustomobject]@{ Name = 'Desktop'; Folder = [Environment]::GetFolderPath('Desktop') },
        [pscustomobject]@{ Name = 'Start menu'; Folder = [Environment]::GetFolderPath('Programs') }
    )
}

function Get-ShortcutTarget {
    # Read through the shell, which keeps the path in Unicode (WScript.Shell gives it in the ANSI code
    # page, which cannot hold the Japanese folder names of this job).
    param([string]$Path)
    try {
        $folder = (New-Object -ComObject Shell.Application).Namespace([System.IO.Path]::GetDirectoryName($Path))
        $item = if ($folder) { $folder.ParseName([System.IO.Path]::GetFileName($Path)) } else { $null }
        if ($item -and $item.IsLink) { return [string]$item.GetLink.Path }
        return ''
    } catch {
        return ''
    }
}

function Get-FolderProcess {
    # Running programs whose file is inside one of $Roots.
    param([string[]]$Roots)
    $found = @()
    foreach ($process in @(Get-Process -ErrorAction SilentlyContinue)) {
        $path = $null
        try { $path = $process.Path } catch { }
        if (-not $path) { continue }
        foreach ($root in $Roots) {
            if (Test-PathUnder $path $root) {
                $found += $process
                break
            }
        }
    }
    return $found
}

function Stop-ProcessTree {
    param([int]$Id)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & taskkill.exe /T /F /PID $Id 2>&1 | Out-Null
    } catch {
    } finally {
        $ErrorActionPreference = $previous
    }
}

function Invoke-Native {
    # A program from PATH, its output into the step log; returns its exit code.
    param([string]$Program, [string[]]$Arguments)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $Program @Arguments 2>&1 | ForEach-Object { Write-Host ('   ' + $_) }
        return $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
}

function Get-CmdLine {
    # cmd.exe /s /c "...": cmd drops the outer quotes and runs the rest as if it had been typed.
    param([string]$CommandLine, [string]$InputFile, [string]$OutputFile)
    $stdin = '"' + $InputFile + '"'
    if ($InputFile -eq 'NUL') { $stdin = 'NUL' }
    return ('/d /s /c "{0} < {1} > "{2}" 2>&1"' -f $CommandLine, $stdin, $OutputFile)
}

function Invoke-Cmd {
    # Runs $CommandLine through cmd.exe, as a double-click (or Settings → Apps) starts it, but with
    # standard input from $InputFile ('NUL' for none) and all output into $OutputFile. Returns the exit
    # code, or $null when it did not end in time (the whole process tree is then ended).
    param([string]$CommandLine, [string]$InputFile, [string]$OutputFile, [string]$WorkingDirectory, [int]$TimeoutSeconds)
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = Join-Path $env:SystemRoot 'System32\cmd.exe'
    $psi.Arguments = Get-CmdLine $CommandLine $InputFile $OutputFile
    $psi.WorkingDirectory = $WorkingDirectory
    $psi.UseShellExecute = $false
    Write-Host ('   cmd.exe {0}' -f $psi.Arguments)
    $process = [System.Diagnostics.Process]::Start($psi)
    try {
        if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
            Stop-ProcessTree $process.Id
            return $null
        }
        return $process.ExitCode
    } finally {
        $process.Dispose()
    }
}

function Invoke-Captured {
    # Starts $Path directly with standard input closed. Returns ExitCode ($null after a timeout, when
    # the process tree is ended), Output (standard output then standard error, read as UTF-8) and TimedOut.
    param([string]$Path, [string]$Arguments, [string]$WorkingDirectory, [int]$TimeoutSeconds)
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Path
    $psi.Arguments = $Arguments
    $psi.WorkingDirectory = $WorkingDirectory
    $psi.UseShellExecute = $false
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = $Utf8
    $psi.StandardErrorEncoding = $Utf8
    $process = [System.Diagnostics.Process]::Start($psi)
    try {
        $process.StandardInput.Close()
        $out = $process.StandardOutput.ReadToEndAsync()
        $err = $process.StandardError.ReadToEndAsync()
        $finished = $process.WaitForExit($TimeoutSeconds * 1000)
        if (-not $finished) { Stop-ProcessTree $process.Id }
        $text = ''
        if ($out.Wait(15000)) { $text += $out.Result }
        if ($err.Wait(15000)) { $text += $err.Result }
        $code = $null
        if ($finished) { $code = $process.ExitCode }
        return [pscustomobject]@{ ExitCode = $code; Output = $text; TimedOut = (-not $finished) }
    } finally {
        $process.Dispose()
    }
}

# ---- the steps -----------------------------------------------------------------------

function Set-ZoneMark {
    # The Mark of the Web, as a browser (or Explorer's "Extract All") writes it on a downloaded file.
    param([string]$Path, [string[]]$Lines)
    $text = (@('[ZoneTransfer]', 'ZoneId=3') + $Lines) -join "`r`n"
    Set-Content -LiteralPath $Path -Stream 'Zone.Identifier' -Value ($text + "`r`n") -Encoding Ascii -NoNewline
}

function Test-ZoneMark {
    param([string]$Path)
    try {
        $text = @(Get-Content -LiteralPath $Path -Stream 'Zone.Identifier' -ErrorAction Stop) -join "`n"
        return [bool]($text -match '(?m)^ZoneId=3\s*$')
    } catch {
        return $false
    }
}

function Set-HomeEnvironment {
    # As on a home PC: no UTF-8 mode, no PYTHONIOENCODING, no uv on PATH (the children inherit this).
    foreach ($name in @('PYTHONUTF8', 'PYTHONIOENCODING')) {
        if (Test-Path -LiteralPath ('Env:' + $name)) { Remove-Item -LiteralPath ('Env:' + $name) }
    }
    $paths = Get-PathWithoutUv $env:Path
    $env:Path = $paths.Path
    if (@($paths.Hidden).Count -gt 0) {
        Write-Note ('PATH without the folders that hold a uv.exe: ' + (@($paths.Hidden) -join ', '))
    }
    $codePage = Get-RegistryValue 'HKLM:\SYSTEM\CurrentControlSet\Control\Nls\CodePage' 'ACP'
    Write-Note ('PYTHONUTF8 and PYTHONIOENCODING are not set; the ANSI code page is {0}' -f $codePage)
}

function Install-Copy {
    # install.bat of the copy in $Root, started as a double-click starts it, answers from NUL.
    # Returns $true when it reported success.
    param([string]$Root, [string]$Label, [string]$Log)
    $bat = Join-Path $Root 'scripts\install.bat'
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $code = Invoke-Cmd -CommandLine ('"' + $bat + '"') -InputFile 'NUL' -OutputFile $Log `
        -WorkingDirectory (Split-Path -Parent $bat) -TimeoutSeconds ($InstallMinutes * 60)
    $seconds = [int]$watch.Elapsed.TotalSeconds
    # Which uv: the one uv's official installer put in place (its "downloading uv ..." line, the path of a PC
    # without uv), or one the installer found on this machine.
    $output = @((Read-TextFile $Log) -split "`r?`n")
    $used = @($output | Where-Object { $_ -match '^\s*uv:\s' } | Select-Object -First 1)
    $fetched = @($output | Where-Object { $_ -match '^\s*downloading uv\s' } | Select-Object -First 1)
    if ($used.Count -gt 0 -and $fetched.Count -gt 0) {
        Write-Note ('{0}: the installer downloaded uv with uv''s official installer ({1}) and used {2}' -f $Label, $fetched[0].Trim(), $used[0].Trim())
    } elseif ($used.Count -gt 0) {
        Write-Note ('{0}: the installer used a uv that was already on this machine: {1}' -f $Label, $used[0].Trim())
    }
    if ($null -eq $code) {
        Write-Failed ('{0}: install.bat did not finish in {1} minutes and was ended: {2}' -f $Label, $InstallMinutes, (Get-LogTail $Log))
        return $false
    }
    if ($code -ne 0) {
        Write-Failed ('{0}: install.bat ended with exit code {1} after {2} s: {3}' -f $Label, $code, $seconds, (Get-LogTail $Log))
        return $false
    }
    Write-Ok ('{0}: install.bat finished (exit code 0) in {1} s' -f $Label, $seconds)
    return $true
}

function Copy-InstallLog {
    # The installer's own log next to its scripts (spec wi-05), copied for the job summary.
    param([string]$Root, [string]$Destination)
    $folder = Join-Path $Root 'scripts'
    $logs = @(Get-ChildItem -LiteralPath $folder -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -like '*log*' -and @('.txt', '.log') -contains $_.Extension.ToLowerInvariant() })
    if ($logs.Count -eq 0) {
        Write-Failed ('no log file next to the scripts in {0}' -f $folder)
        return
    }
    Copy-Item -LiteralPath $logs[0].FullName -Destination $Destination -Force
    Write-Ok ('the installer kept its log next to the scripts: {0}' -f $logs[0].FullName)
}

function Test-UninstallEntry {
    # The Settings → Apps entry of the copy in $Root (spec wi-06).
    param([string]$Root, [string]$Label)
    if (-not (Test-RegistryKey $UninstallKey)) {
        Write-Failed ('{0}: no Settings → Apps entry ({1})' -f $Label, $UninstallKey)
        return
    }
    $name = [string](Get-RegistryValue $UninstallKey 'DisplayName')
    Write-Check ($name -ceq $DisplayName) ('{0}: Settings → Apps lists "{1}"' -f $Label, $name) ('expected "{0}"' -f $DisplayName)
    $version = Get-ProjectVersion (Join-Path $Root 'pyproject.toml')
    $shown = [string](Get-RegistryValue $UninstallKey 'DisplayVersion')
    Write-Check ($version -ne '' -and $shown -eq $version) ('{0}: DisplayVersion {1}' -f $Label, $shown) ('pyproject.toml says "{0}"' -f $version)
    $location = [string](Get-RegistryValue $UninstallKey 'InstallLocation')
    Write-Check (Test-SamePath $location $Root) ('{0}: InstallLocation {1}' -f $Label, $location) ('expected {0}' -f $Root)
    $command = [string](Get-RegistryValue $UninstallKey 'UninstallString')
    $bat = Join-Path $Root 'scripts\uninstall.bat'
    Write-Check ($command.IndexOf($bat, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) ('{0}: UninstallString {1}' -f $Label, $command) ('expected it to run {0}' -f $bat)
    $icon = Get-IconFile ([string](Get-RegistryValue $UninstallKey 'DisplayIcon'))
    Write-Check ($icon -ne '' -and (Test-Path -LiteralPath $icon -PathType Leaf)) ('{0}: DisplayIcon {1}' -f $Label, $icon) 'no such file'
    foreach ($flag in @('NoModify', 'NoRepair')) {
        $value = Get-RegistryValue $UninstallKey $flag
        Write-Check ($value -eq 1) ('{0}: {1} = {2}' -f $Label, $flag, $value) 'expected 1'
    }
    $size = Get-RegistryValue $UninstallKey 'EstimatedSize'
    Write-Check ($size -gt 0) ('{0}: EstimatedSize = {1} KB' -f $Label, $size) 'expected the size of the folder'
}

function Test-Installation {
    # What install.bat promises for the copy in $Root: its launcher, both shortcuts starting a program
    # in the folder, and the Settings → Apps entry.
    param([string]$Root, [string]$Label)
    $launcher = Join-Path $Root '.venv\Scripts\hayatew.exe'
    Write-Check (Test-Path -LiteralPath $launcher -PathType Leaf) ('{0}: the launcher exists: {1}' -f $Label, $launcher)
    foreach ($place in Get-ShortcutFolder) {
        $shortcut = Join-Path $place.Folder $ShortcutName
        if (-not (Test-Path -LiteralPath $shortcut -PathType Leaf)) {
            Write-Failed ('{0}: no {1} shortcut ({2})' -f $Label, $place.Name, $shortcut)
            continue
        }
        $target = Get-ShortcutTarget $shortcut
        $ok = ($target -ne '' -and (Test-PathUnder $target $Root) -and (Test-Path -LiteralPath $target -PathType Leaf))
        Write-Check $ok ('{0}: the {1} shortcut starts {2}' -f $Label, $place.Name, $target) ('expected a program in {0}' -f $Root)
    }
    Test-UninstallEntry -Root $Root -Label $Label
}

function Test-ManagedPython {
    # The environment's Python is uv's own, not the runner's (spec wi-12: a home PC has no runner Python).
    param([string]$Root)
    $venvHome = ''
    foreach ($line in @((Read-TextFile (Join-Path $Root '.venv\pyvenv.cfg')) -split "`r?`n")) {
        if ($line -match '^\s*home\s*=\s*(.+?)\s*$') { $venvHome = $Matches[1] }
    }
    $runner = @(@($env:RUNNER_TOOL_CACHE, $env:AGENT_TOOLSDIRECTORY, 'C:\hostedtoolcache') | Where-Object { $_ } |
        Where-Object { Test-PathUnder $venvHome $_ })
    Write-Check ($venvHome -ne '' -and $runner.Count -eq 0) ('the environment runs on uv''s own Python: home = {0}' -f $venvHome) 'expected a Python that uv downloaded'
}

function Test-Launcher {
    # The installed launcher (what the shortcuts start) runs: hayatew.exe --version.
    param([string]$Root)
    $expected = 'Hayate ' + (Get-ProjectVersion (Join-Path $Root 'pyproject.toml'))
    $run = Invoke-Captured -Path (Join-Path $Root '.venv\Scripts\hayatew.exe') -Arguments '--version' -WorkingDirectory $Root -TimeoutSeconds 120
    $text = $run.Output.Trim()
    if ($run.TimedOut) {
        Write-Failed 'the launcher hayatew.exe --version did not end in 120 s'
        return
    }
    if ($run.ExitCode -ne 0) {
        Write-Failed ('the launcher hayatew.exe --version ended with exit code {0}: {1}' -f $run.ExitCode, (Get-Brief $text))
        return
    }
    if ($text) {
        Write-Check ($text.Contains($expected)) ('the installed launcher starts: hayatew.exe --version printed "{0}"' -f (Get-Brief $text)) ('expected "{0}"' -f $expected)
        return
    }
    Write-Note 'hayatew.exe --version ended with exit code 0 but printed nothing (it is a window program); asking hayate.exe'
    $run = Invoke-Captured -Path (Join-Path $Root '.venv\Scripts\hayate.exe') -Arguments '--version' -WorkingDirectory $Root -TimeoutSeconds 120
    Write-Check ($run.ExitCode -eq 0 -and $run.Output.Contains($expected)) ('the installed hayate.exe --version printed "{0}"' -f (Get-Brief $run.Output)) ('exit code {0}; expected "{1}"' -f $run.ExitCode, $expected)
}

function Test-SelfTest {
    # The self-test without a sign-in: it must run to its end; its report goes to the job summary.
    param([string]$Root, [string]$OutputFile)
    $used = 'hayatew.exe'
    $run = Invoke-Captured -Path (Join-Path $Root '.venv\Scripts\hayatew.exe') -Arguments '--selftest' -WorkingDirectory $Root -TimeoutSeconds 240
    if (-not $run.TimedOut -and -not $run.Output.Trim()) {
        Write-Note 'hayatew.exe --selftest printed nothing (it is a window program); running hayate.exe --selftest for the report'
        $used = 'hayate.exe'
        $run = Invoke-Captured -Path (Join-Path $Root '.venv\Scripts\hayate.exe') -Arguments '--selftest' -WorkingDirectory $Root -TimeoutSeconds 240
    }
    $header = '{0} --selftest (no sign-in on this machine), exit code {1}' -f $used, $run.ExitCode
    [System.IO.File]::WriteAllText($OutputFile, $header + "`r`n" + $run.Output, $Utf8)
    if ($run.TimedOut) {
        Write-Failed ('the self-test ({0} --selftest) did not end in 240 s' -f $used)
        return
    }
    Test-SelfTestReport -Text $run.Output -ExitCode $run.ExitCode -Used $used
}

function Test-NothingLeftRunning {
    # The uninstaller refuses to run while a program from its folder runs: nothing may stay behind.
    param([string]$Root, [string]$After)
    $deadline = (Get-Date).AddSeconds(20)
    $left = @(Get-FolderProcess -Roots $Root)
    while ($left.Count -gt 0 -and (Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 500
        $left = @(Get-FolderProcess -Roots $Root)
    }
    if ($left.Count -eq 0) {
        Write-Ok ('no program from the folder is left running after {0}' -f $After)
        return
    }
    Write-Failed ('still running 20 s after {0}: {1}' -f $After, (@($left | ForEach-Object { '{0} {1}' -f $_.Id, $_.Path }) -join ', '))
    $left | Stop-Process -Force -ErrorAction SilentlyContinue
}

function Write-RunningNote {
    $running = @(Get-FolderProcess -Roots @($FirstRoot, $SecondRoot))
    if ($running.Count -gt 0) {
        Write-Note ('programs from the test folders are running: ' + (@($running | ForEach-Object { '{0} {1}' -f $_.Id, $_.Path }) -join ', '))
    }
}

function Get-AutostartArgument {
    # python -c arguments: (turn autostart on as the app's setting does, then) write autostart.command_line(),
    # the Run value the app would write for this folder, to $OutFile.
    param([bool]$TurnOn, [string]$OutFile)
    $code = 'import sys; from hayate.ui import autostart; '
    if ($TurnOn) { $code += 'autostart.set_enabled(True); ' }
    $code += "open(sys.argv[1], 'w', encoding='utf-8').write(autostart.command_line())"
    return ('-c "{0}" "{1}"' -f $code, $OutFile)
}

function Test-RunValue {
    param([string]$Value, [string]$Expected, [string]$Text)
    if ($Value -and $Expected -and $Value -ceq $Expected) {
        Write-Ok ('{0}: {1}' -f $Text, $Value)
    } elseif ($Value -and $Expected -and $Value -eq $Expected) {
        Write-Ok ('{0}: {1}' -f $Text, $Value)
        Write-Note ('the Run value differs from autostart.command_line() in letter case only: {0}' -f $Expected)
    } else {
        Write-Failed ('{0}: the Run value is "{1}"; hayate/ui/autostart.py writes "{2}"' -f $Text, $Value, $Expected)
    }
}

function Test-LeftForCopy {
    # After another folder's uninstaller: what points to the copy in $Root is still there.
    param([string]$Root)
    foreach ($place in Get-ShortcutFolder) {
        $shortcut = Join-Path $place.Folder $ShortcutName
        $target = ''
        if (Test-Path -LiteralPath $shortcut -PathType Leaf) { $target = Get-ShortcutTarget $shortcut }
        Write-Check ($target -ne '' -and (Test-PathUnder $target $Root)) ('the {0} shortcut of the second folder stays ({1})' -f $place.Name, $shortcut) ('gone, or it starts "{0}"' -f $target)
    }
    $location = [string](Get-RegistryValue $UninstallKey 'InstallLocation')
    Write-Check (Test-SamePath $location $Root) ('the Settings → Apps entry of the second folder stays ({0})' -f $location) 'gone, or it names another folder'
    $command = [string](Get-RegistryValue $RunKey $RunValueName)
    Write-Check (Test-PathUnder (Get-CommandProgram $command) $Root) ('the Run value starts the second folder''s Hayate ({0})' -f $command) 'gone, or it starts another program'
    Write-Check (Test-Path -LiteralPath $DataDir) ('the answer Enter kept the data folder {0}' -f $DataDir) 'it was removed'
}

# ---- the phases ------------------------------------------------------------------------

function Invoke-PreparePhase {
    [void][System.IO.Directory]::CreateDirectory($Downloads)
    $zip = Join-Path $Downloads 'taiga-main.zip'
    $again = Join-Path $Downloads 'taiga-main (1).zip'
    foreach ($path in @($zip, $again)) {
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }
    }
    # GitHub's ZIP is git archive on a server without autocrlf: files keep the line ends they are stored with.
    $code = Invoke-Native 'git' @('-C', $Source, '-c', 'core.autocrlf=false', 'archive', '--format=zip', '--prefix=taiga-main/', '-o', $zip, 'HEAD')
    if ($code -ne 0 -or -not (Test-Path -LiteralPath $zip -PathType Leaf)) {
        throw ('git archive did not make the ZIP (exit code {0})' -f $code)
    }
    Copy-Item -LiteralPath $zip -Destination $again
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $copies = @(
        [pscustomobject]@{ Zip = $zip; Root = $FirstRoot },
        [pscustomobject]@{ Zip = $again; Root = $SecondRoot }
    )
    foreach ($copy in $copies) {
        Set-ZoneMark $copy.Zip @('ReferrerUrl=https://github.com/', 'HostUrl=https://codeload.github.com/')
        Write-Check (Test-ZoneMark $copy.Zip) ('the ZIP is marked as downloaded from the internet (Zone.Identifier, ZoneId=3): {0} ({1} bytes)' -f $copy.Zip, (Get-Item -LiteralPath $copy.Zip).Length)
        $parent = Split-Path -Parent $copy.Root
        if (Test-Path -LiteralPath $parent) { Remove-Item -LiteralPath $parent -Recurse -Force }
        [System.IO.Compression.ZipFile]::ExtractToDirectory($copy.Zip, $parent)
        # Explorer's "Extract All" passes the mark on to the extracted files.
        $files = @(Get-ChildItem -LiteralPath $copy.Root -Recurse -File -Force)
        foreach ($file in $files) { Set-ZoneMark $file.FullName @('ReferrerUrl=' + $copy.Zip) }
        $needed = @('pyproject.toml', 'uv.lock', 'scripts\install.bat', 'scripts\install.ps1', 'scripts\uninstall.bat', 'scripts\uninstall.ps1')
        $missing = @($needed | Where-Object { -not (Test-Path -LiteralPath (Join-Path $copy.Root $_) -PathType Leaf) })
        $unmarked = @($needed | Where-Object { (Test-Path -LiteralPath (Join-Path $copy.Root $_)) -and -not (Test-ZoneMark (Join-Path $copy.Root $_)) })
        Write-Check ($files.Count -gt 0 -and $missing.Count -eq 0 -and $unmarked.Count -eq 0) ('extracted {0} files, each marked as downloaded, into {1}' -f $files.Count, $copy.Root) ('missing: {0}; not marked: {1}' -f ($missing -join ', '), ($unmarked -join ', '))
        $extra = @(@('.git', '.venv') | Where-Object { Test-Path -LiteralPath (Join-Path $copy.Root $_) })
        Write-Check ($extra.Count -eq 0) 'the extracted folder has no .git and no .venv, as a downloaded ZIP' ('found: {0}' -f ($extra -join ', '))
    }
}

function Invoke-InstallPhase {
    Set-HomeEnvironment
    if (-not (Test-Path -LiteralPath (Join-Path $FirstRoot 'scripts\install.bat') -PathType Leaf)) {
        throw ('the prepared folder is missing: {0}' -f $FirstRoot)
    }
    $done = Install-Copy -Root $FirstRoot -Label 'first folder' -Log (Join-Path $OutDir 'install-a.txt')
    Copy-InstallLog -Root $FirstRoot -Destination (Join-Path $OutDir 'install-log-a.txt')
    if (-not $done) { return }
    Test-Installation -Root $FirstRoot -Label 'first folder'
    $claude = Join-Path $FirstRoot '.venv\Lib\site-packages\claude_agent_sdk\_bundled\claude.exe'
    Write-Check (Test-Path -LiteralPath $claude -PathType Leaf) ('the bundled Claude Code is in place: {0}' -f $claude)
    Test-ManagedPython -Root $FirstRoot
    Test-Launcher -Root $FirstRoot
    Test-SelfTest -Root $FirstRoot -OutputFile (Join-Path $OutDir 'selftest.txt')
    Test-NothingLeftRunning -Root $FirstRoot -After 'the self-test'
}

function Invoke-UpdatePhase {
    Set-HomeEnvironment
    $python = Join-Path $FirstRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        Write-Failed 'skipped: the first folder was not installed'
        return
    }
    $file = Join-Path $OutDir 'run-command-a.txt'
    $run = Invoke-Captured -Path $python -Arguments (Get-AutostartArgument -TurnOn $true -OutFile $file) -WorkingDirectory $FirstRoot -TimeoutSeconds 120
    $expected = Read-TextFile $file
    $value = [string](Get-RegistryValue $RunKey $RunValueName)
    Write-Check ($run.ExitCode -eq 0 -and $value -ne '' -and $value -eq $expected) ('autostart turned on in the first folder, as the app''s setting does: {0}' -f $value) (Get-Brief $run.Output)
    if (-not (Install-Copy -Root $SecondRoot -Label 'second folder (update)' -Log (Join-Path $OutDir 'install-b.txt'))) { return }
    Test-Installation -Root $SecondRoot -Label 'second folder'
    $file = Join-Path $OutDir 'run-command-b.txt'
    $run = Invoke-Captured -Path (Join-Path $SecondRoot '.venv\Scripts\python.exe') -Arguments (Get-AutostartArgument -TurnOn $false -OutFile $file) -WorkingDirectory $SecondRoot -TimeoutSeconds 120
    if ($run.ExitCode -ne 0) { Write-Note ('autostart.command_line() of the second folder: exit code {0}: {1}' -f $run.ExitCode, (Get-Brief $run.Output)) }
    Test-RunValue -Value ([string](Get-RegistryValue $RunKey $RunValueName)) -Expected (Read-TextFile $file) -Text 'the update moved autostart to the second folder'
    # spec wi-01: after an update into another folder, the installer's last message lists the earlier
    # folder, on a line of its own, as no longer used (it may be deleted).
    $named = @(@((Read-TextFile (Join-Path $OutDir 'install-b.txt')) -split "`r?`n") | Where-Object { Test-SamePath $_ $FirstRoot }).Count -gt 0
    Write-Check $named ('the update''s last message lists the first folder as no longer used: {0}' -f $FirstRoot) 'install.bat of the second folder did not list it'
}

function Invoke-UninstallOldPhase {
    if (-not (Test-Path -LiteralPath (Join-Path $SecondRoot '.venv\Scripts\hayatew.exe') -PathType Leaf)) {
        Write-Failed 'skipped: the second folder was not installed'
        return
    }
    Write-RunningNote
    # The first folder started once after the update (an old pinned shortcut, its Hayate.bat) takes autostart
    # over, as its app does at start: autostart.refresh(). Its uninstaller then gives autostart back to the
    # second folder: deleted, nothing would turn it on again.
    $python = Join-Path $FirstRoot '.venv\Scripts\python.exe'
    $run = Invoke-Captured -Path $python -Arguments '-c "from hayate.ui import autostart; print(autostart.refresh())"' -WorkingDirectory $FirstRoot -TimeoutSeconds 120
    $taken = [string](Get-RegistryValue $RunKey $RunValueName)
    Write-Check ($run.ExitCode -eq 0 -and (Test-PathUnder (Get-CommandProgram $taken) $FirstRoot)) ('the first folder, started once after the update, took autostart over: {0}' -f $taken) (Get-Brief $run.Output)
    $bat = Join-Path $FirstRoot 'scripts\uninstall.bat'
    $answer = Join-Path $OutDir 'answer-enter.txt'
    [System.IO.File]::WriteAllText($answer, "`r`n", [System.Text.Encoding]::ASCII)
    $log = Join-Path $OutDir 'uninstall-a.txt'
    $code = Invoke-Cmd -CommandLine ('"' + $bat + '"') -InputFile $answer -OutputFile $log -WorkingDirectory (Split-Path -Parent $bat) -TimeoutSeconds 180
    Write-Check ($code -eq 0) ('the first folder''s uninstall.bat, answered with Enter, finished (exit code {0})' -f $code) (Get-LogTail $log)
    Test-LeftForCopy -Root $SecondRoot
    Test-RunValue -Value ([string](Get-RegistryValue $RunKey $RunValueName)) -Expected (Read-TextFile (Join-Path $OutDir 'run-command-b.txt')) -Text 'the first folder''s uninstaller gave autostart back to the second folder'
}

function Write-StdinProbe {
    # Notes which step of the uninstaller's chain an answer given on standard input reaches: a script that
    # reads one line as uninstall.ps1 does ($input, else [Console]::In), started directly, and from a .bat
    # started as Settings → Apps starts the uninstaller (cmd.exe /d /c "if exist ..."). That .bat begins
    # with the code-page lines of $Bat as they are, as they were before chcp read from NUL, or with none.
    # Notes only; the checks follow.
    param([string]$AnswerFile, [string]$Bat)
    try {
        $reader = Join-Path $OutDir 'stdin-probe.ps1'
        $readerLines = @(
            '# Reads one line of standard input as uninstall.ps1 does (Read-Answer).',
            'param()',
            '$piped = $input',
            '$from = ''$input''',
            'if ($piped -is [System.Collections.IEnumerator] -and $piped.MoveNext()) {',
            '    $line = [string]$piped.Current',
            '} else {',
            '    $from = ''[Console]::In''',
            '    $line = [Console]::In.ReadLine()',
            '}',
            'if ($null -eq $line) { $line = ''(end of input)'' } else { $line = ''['' + $line + '']'' }',
            '''redirected='' + [Console]::IsInputRedirected + '', read from '' + $from + '': '' + $line'
        )
        [System.IO.File]::WriteAllText($reader, (($readerLines + @('')) -join "`r`n"), $Utf8)
        $call = 'powershell -NoProfile -ExecutionPolicy Bypass -File "' + $reader + '"'
        $runs = [ordered]@{ 'started directly' = $call }
        $wrapper = @([System.IO.File]::ReadAllLines($Bat, $Utf8))
        $end = 0
        while ($end -lt $wrapper.Count -and -not $wrapper[$end].StartsWith('set "HAYATE_RESULT=')) { $end++ }
        if ($end -ge $wrapper.Count) {
            Write-Note ('[stdin probe] {0} has no line set "HAYATE_RESULT=...": the .bat probes are left out' -f $Bat)
        } else {
            $preamble = @($wrapper | Select-Object -First $end)  # what it runs before its script
            $variants = [ordered]@{
                'with the code-page lines of uninstall.bat' = $preamble
                'with those lines as they were (chcp sharing the input)' = @($preamble | ForEach-Object { $_.Replace(' ^<nul', '').Replace(' <nul', '') })
                'without code-page lines' = @('@echo off', 'setlocal')
            }
            $cmd = Join-Path $env:SystemRoot 'System32\cmd.exe'
            $number = 0
            foreach ($name in $variants.Keys) {
                $number++
                $probeBat = Join-Path $OutDir ('stdin-probe-{0}.bat' -f $number)
                [System.IO.File]::WriteAllText($probeBat, ((@($variants[$name]) + @($call, '')) -join "`r`n"), $Utf8)
                $runs[('from a .bat {0}' -f $name)] = '"' + $cmd + '" /d /c "if exist "' + $probeBat + '" ("' + $probeBat + '") else (echo missing)"'
            }
        }
        $number = 0
        foreach ($name in $runs.Keys) {
            $number++
            $log = Join-Path $OutDir ('stdin-probe-{0}.txt' -f $number)
            $code = Invoke-Cmd -CommandLine $runs[$name] -InputFile $AnswerFile -OutputFile $log -WorkingDirectory (Join-Path $env:SystemRoot 'System32') -TimeoutSeconds 60
            Write-Note ('[stdin probe] the reader {0} (exit code {1}): {2}' -f $name, $code, (Get-LogTail $log))
        }
    } catch {
        Write-Note ('[stdin probe] could not run: {0}' -f $_.Exception.Message)
    }
}

function Invoke-UninstallPhase {
    $ownBat = Join-Path $SecondRoot 'scripts\uninstall.bat'
    $command = [string](Get-RegistryValue $UninstallKey 'UninstallString')
    if ($command) {
        Write-Check ($command.IndexOf($ownBat, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) ('Settings → Apps runs the second folder''s uninstaller: {0}' -f $command)
    } else {
        Write-Failed 'the Settings → Apps entry has no UninstallString: running the second folder''s uninstall.bat directly'
        $command = '"' + $ownBat + '"'
    }
    if (-not (Test-Path -LiteralPath $DataDir)) {
        [void][System.IO.Directory]::CreateDirectory($DataDir)
        [System.IO.File]::WriteAllText((Join-Path $DataDir 'ci-marker.txt'), 'made by the CI so that the uninstaller asks', $Utf8)
        Write-Note ('the data folder did not exist; made it so that the uninstaller asks: {0}' -f $DataDir)
    }
    Write-RunningNote
    $answer = Join-Path $OutDir 'answer-y.txt'
    [System.IO.File]::WriteAllText($answer, "y`r`n", [System.Text.Encoding]::ASCII)
    Write-StdinProbe -AnswerFile $answer -Bat $ownBat
    $log = Join-Path $OutDir 'uninstall-b.txt'
    $code = Invoke-Cmd -CommandLine $command -InputFile $answer -OutputFile $log -WorkingDirectory (Join-Path $env:SystemRoot 'System32') -TimeoutSeconds 180
    Write-Check ($code -eq 0) ('the uninstaller, started as Settings → Apps starts it and answered with "y" on standard input, finished (exit code {0})' -f $code) (Get-LogTail $log)
    Write-Check (-not (Test-RegistryKey $UninstallKey)) 'the Settings → Apps entry is gone'
    foreach ($place in Get-ShortcutFolder) {
        $shortcut = Join-Path $place.Folder $ShortcutName
        Write-Check (-not (Test-Path -LiteralPath $shortcut)) ('the {0} shortcut is gone ({1})' -f $place.Name, $shortcut)
    }
    $left = Get-RegistryValue $RunKey $RunValueName
    Write-Check ($null -eq $left) 'the autostart Run value is gone' ('still there: {0}' -f $left)
    Write-Check (-not (Test-Path -LiteralPath $DataDir)) ('the answer "y" removed the data folder {0}' -f $DataDir)
    Write-Note ('the folders themselves stay for the user to delete, as the uninstaller says: {0} and {1}' -f $FirstRoot, $SecondRoot)
}

# ---- main ------------------------------------------------------------------------------

if ($MyInvocation.InvocationName -ne '.') {
    if ($Phases -notcontains $Phase) {
        Write-Host ('usage: home_install.ps1 -Phase {0} [-OutDir FOLDER] [-Source REPOSITORY] [-InstallMinutes N]' -f ($Phases -join '|'))
        exit 2
    }
    try {
        try { [Console]::OutputEncoding = $Utf8 } catch { }
        if ('ハヤテ'.Length -ne 3) {
            throw 'home_install.ps1 must be saved as UTF-8 with a BOM: Windows PowerShell 5.1 read its Japanese text as ANSI'
        }
        [void][System.IO.Directory]::CreateDirectory($OutDir)
        $watch = [System.Diagnostics.Stopwatch]::StartNew()
        switch ($Phase) {
            'prepare' { Invoke-PreparePhase }
            'install' { Invoke-InstallPhase }
            'update' { Invoke-UpdatePhase }
            'uninstall-old' { Invoke-UninstallOldPhase }
            'uninstall' { Invoke-UninstallPhase }
        }
        Write-Note ('the {0} phase took {1} s' -f $Phase, [int]$watch.Elapsed.TotalSeconds)
        exit 0
    } catch {
        Write-Failed ('the {0} phase stopped at line {1}: {2}' -f $Phase, $_.InvocationInfo.ScriptLineNumber, $_.Exception.Message)
        exit 1
    }
}
