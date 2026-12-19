<#
.SYNOPSIS
    Windows PowerShell launcher for steamos-tune (forwards all CLI flags verbatim).
.EXAMPLE
    .\steamos-tune.ps1 deck@steamdeck.local -i C:\path\to\deck_ed25519 --check-updates
    .\steamos-tune.ps1 setup deck@steamdeck.local -i C:\path\to\deck_ed25519 --dry-run
#>

# Note: intentionally NO param([Parameter(...)]) block so PowerShell common
# parameters (-InformationAction, -OutVariable, -Verbose, etc.) never hijack
# short flags like -i, -o, -p, or -V. Forward automatic $args verbatim.

$scriptDir = $PSScriptRoot

function Test-Python39([string]$exe, [string[]]$prefixArgs) {
    if (-not $exe) { return $false }
    try {
        & $exe @prefixArgs -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

$pyExe = $null
$pyPrefix = @()

# 1. Explicit override via STEAMOS_TUNE_PYTHON
if ($env:STEAMOS_TUNE_PYTHON -and (Test-Path -LiteralPath $env:STEAMOS_TUNE_PYTHON)) {
    if (Test-Python39 $env:STEAMOS_TUNE_PYTHON @()) {
        $pyExe = $env:STEAMOS_TUNE_PYTHON
    }
}

# 2. Commands in PATH (py launcher, python3, python; skips WindowsApps stub automatically)
if (-not $pyExe) {
    foreach ($probe in @(
        @{ Name = 'py';      Prefix = @('-3') },
        @{ Name = 'python3'; Prefix = @() },
        @{ Name = 'python';  Prefix = @() }
    )) {
        $cmd = Get-Command $probe.Name -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -and (Test-Python39 $cmd.Source $probe.Prefix)) {
            $pyExe = $cmd.Source
            $pyPrefix = $probe.Prefix
            break
        }
    }
}

# 3. Direct uv-managed Python resolution or `uv run --no-project` fallback
if (-not $pyExe) {
    $uvCmd = Get-Command 'uv' -ErrorAction SilentlyContinue
    if ($uvCmd -and $uvCmd.Source) {
        try {
            $uvPy = (& $uvCmd.Source python find '>=3.9' 2>$null | Select-Object -First 1)
            if ($uvPy -and (Test-Path -LiteralPath $uvPy.Trim()) -and (Test-Python39 $uvPy.Trim() @())) {
                $pyExe = $uvPy.Trim()
                $pyPrefix = @()
            } else {
                $pyExe = $uvCmd.Source
                $pyPrefix = @('run', '--no-project', '--python', '>=3.9', 'python')
            }
        } catch {
            $pyExe = $uvCmd.Source
            $pyPrefix = @('run', '--no-project', '--python', '>=3.9', 'python')
        }
    }
}

# 4. Standard Windows installs, Windows Registry, and local uv/pyenv/scoop runtimes (non-recursive)
if (-not $pyExe) {
    $candidates = New-Object System.Collections.Generic.List[string]

    foreach ($regRoot in @('HKCU:\Software\Python\PythonCore', 'HKLM:\Software\Python\PythonCore')) {
        if (Test-Path -LiteralPath $regRoot) {
            Get-ChildItem -LiteralPath $regRoot -ErrorAction SilentlyContinue |
                Sort-Object -Property PSChildName -Descending |
                ForEach-Object {
                    $ip = Join-Path $_.PSPath 'InstallPath'
                    if (Test-Path -LiteralPath $ip) {
                        $prop = Get-ItemProperty -LiteralPath $ip -ErrorAction SilentlyContinue
                        if ($prop.ExecutablePath) { [void]$candidates.Add($prop.ExecutablePath) }
                        elseif ($prop.'(default)') { [void]$candidates.Add((Join-Path $prop.'(default)' 'python.exe')) }
                    }
                }
        }
    }

    foreach ($glob in @(
        "$env:APPDATA\uv\python\cpython-3*\python.exe",
        "$env:LOCALAPPDATA\uv\python\cpython-3*\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe",
        "$env:ProgramFiles\Python3*\python.exe",
        "C:\Python3*\python.exe",
        "$env:USERPROFILE\scoop\apps\python\current\python.exe",
        "$env:USERPROFILE\.pyenv\pyenv-win\versions\3*\python.exe"
    )) {
        Get-Item -Path $glob -ErrorAction SilentlyContinue |
            Sort-Object -Property FullName -Descending |
            ForEach-Object { [void]$candidates.Add($_.FullName) }
    }

    foreach ($cand in $candidates) {
        if ((Test-Path -LiteralPath $cand) -and (Test-Python39 $cand @())) {
            $pyExe = $cand
            $pyPrefix = @()
            break
        }
    }
}

if (-not $pyExe) {
    [Console]::Error.WriteLine('Error: Python 3.9+ or uv not found. Install uv (https://docs.astral.sh/uv/), set STEAMOS_TUNE_PYTHON, or run with uv run steamos-tune.')
    exit 2
}

$oldPyPath = $env:PYTHONPATH
$env:PYTHONPATH = if ($oldPyPath) { "$scriptDir;$oldPyPath" } else { $scriptDir }
try {
    & $pyExe @pyPrefix -m steamos_tune @args
    exit $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $oldPyPath
}
