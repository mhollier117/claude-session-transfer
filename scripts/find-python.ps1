# find-python.ps1: find a Python 3.12 or newer for the session-transfer engine.
#
# Prints exactly one line of JSON (ASCII only, whatever the console code page), and nothing else:
#   {"found":true,"path":"C:\\...\\python.exe","version":"3.13.1"}    exit code 0
#   {"found":false,"reason":"..."}                                    exit code 1
#
# Order tried:
#   1. py -3                          (the Python launcher)
#   2. every python on PATH           (first one that qualifies)
#   3. %LOCALAPPDATA%\Programs\Python\Python3*\python.exe and %ProgramFiles%\Python3*\python.exe,
#      newest first. A Python that winget has just installed is found here, because the shell
#      that started this script does not see the new PATH yet.
# The Microsoft Store alias (...\WindowsApps\python.exe) is never used, and nothing older than 3.12.
# "path" is the real python.exe (sys.executable), never the py launcher.
#
# Works on Windows PowerShell 5.1 and PowerShell 7. Run it as:
#   powershell -NoProfile -ExecutionPolicy Bypass -File "<plugin>\scripts\find-python.ps1"
#
# -SearchRoot replaces the two install folders of step 3 (the tests use it: Windows resets
# %ProgramFiles% in every new process, so it cannot be pointed elsewhere). The skills never pass it.

param([string[]]$SearchRoot)

$ErrorActionPreference = 'Continue'
$Minimum = [version]'3.12'
# Python prints its own facts as JSON (json.dumps escapes non-ASCII). Single quotes only inside:
# Windows PowerShell 5.1 drops embedded double quotes from native command arguments.
$Probe = 'import json,sys;print(json.dumps({''path'':sys.executable,''version'':''%d.%d.%d''%sys.version_info[:3]}))'

function ConvertTo-AsciiJson($Object) {
    $json = $Object | ConvertTo-Json -Compress
    [regex]::Replace($json, '[^\x00-\x7F]', { param($m) '\u{0:x4}' -f [int][char]$m.Value })
}

function Test-StoreAlias([string]$Path) {
    return $Path -match '\\WindowsApps\\'
}

# Runs one candidate. Returns an object {path, version, parsed} when it qualifies, else a string
# saying why not.
function Invoke-Probe([string]$Exe, [string[]]$Prefix) {
    try {
        $out = $null | & $Exe @Prefix -I -c $Probe 2>$null
        $code = $LASTEXITCODE
    } catch {
        return "could not be run ($($_.Exception.Message))"
    }
    if ($code -ne 0) { return "exited with code $code" }
    $line = @($out | Where-Object { "$_" -match '^\s*\{' }) | Select-Object -Last 1
    if (-not $line) { return 'did not report a version' }
    try {
        $info = "$line" | ConvertFrom-Json
    } catch {
        return 'printed something unexpected'
    }
    $path = [string]$info.path
    $text = [string]$info.version
    $parsed = $null
    if (-not $path) { return 'did not report its path' }
    if (-not [version]::TryParse($text, [ref]$parsed)) { return "reported version '$text'" }
    if (Test-StoreAlias $path) { return 'is the Microsoft Store alias' }
    if ($parsed -lt $Minimum) { return "is Python $text, older than 3.12" }
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return "reported $path, which does not exist" }
    return [pscustomobject]@{ path = $path; version = $text; parsed = $parsed }
}

try {
    $tried = New-Object System.Collections.Generic.List[string]
    $found = $null

    # 1. py -3
    $launcher = Get-Command py -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $launcher) {
        $tried.Add('py: not installed')
    } elseif (Test-StoreAlias $launcher.Source) {
        $tried.Add('py: Microsoft Store alias, skipped')
    } else {
        $r = Invoke-Probe $launcher.Source @('-3')
        if ($r -is [string]) { $tried.Add("py -3 $r") } else { $found = $r }
    }

    # 2. python on PATH, in PATH order
    if (-not $found) {
        $onPath = @(Get-Command python -CommandType Application -All -ErrorAction SilentlyContinue)
        if ($onPath.Count -eq 0) { $tried.Add('python: not on PATH') }
        foreach ($cmd in $onPath) {
            if (Test-StoreAlias $cmd.Source) {
                $tried.Add("$($cmd.Source): Microsoft Store alias, skipped")
                continue
            }
            $r = Invoke-Probe $cmd.Source @()
            if ($r -is [string]) { $tried.Add("$($cmd.Source) $r"); continue }
            $found = $r
            break
        }
    }

    # 3. Standard install folders, newest version first
    if (-not $found) {
        $roots = @()
        if ($PSBoundParameters.ContainsKey('SearchRoot')) {
            $roots = @($SearchRoot | Where-Object { $_ })
        } else {
            if ($env:LOCALAPPDATA) { $roots += (Join-Path $env:LOCALAPPDATA 'Programs\Python') }
            if ($env:ProgramFiles) { $roots += $env:ProgramFiles }
        }
        $good = @()
        foreach ($root in $roots) {
            $dirs = @(Get-ChildItem -LiteralPath $root -Directory -Filter 'Python3*' -ErrorAction SilentlyContinue)
            foreach ($dir in $dirs) {
                $exe = Join-Path $dir.FullName 'python.exe'
                if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { continue }
                $r = Invoke-Probe $exe @()
                if ($r -is [string]) { $tried.Add("$exe $r") } else { $good += $r }
            }
        }
        if ($good.Count -gt 0) {
            $found = $good | Sort-Object -Property parsed -Descending | Select-Object -First 1
        } else {
            $tried.Add("no Python 3.12+ in $($roots -join ' or ')")
        }
    }

    if ($found) {
        ConvertTo-AsciiJson ([ordered]@{ found = $true; path = $found.path; version = $found.version })
        exit 0
    }
    $reason = 'No Python 3.12 or newer was found. Tried: ' + ($tried -join '; ')
    ConvertTo-AsciiJson ([ordered]@{ found = $false; reason = $reason })
    exit 1
} catch {
    ConvertTo-AsciiJson ([ordered]@{ found = $false; reason = "The Python check failed: $($_.Exception.Message)" })
    exit 1
}
