<#
.SYNOPSIS
    Windows PowerShell launcher for steamos-doctor (forwards all CLI flags verbatim).
.EXAMPLE
    .\steamos-doctor.ps1 deck@steamdeck.local -i C:\path\to\deck_ed25519 --check-updates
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

# 1. Explicit override via STEAMOS_DOCTOR_PYTHON
if ($env:STEAMOS_DOCTOR_PYTHON -and (Test-Path -LiteralPath $env:STEAMOS_DOCTOR_PYTHON)) {
    if (Test-Python39 $env:STEAMOS_DOCTOR_PYTHON @()) {
        $pyExe = $env:STEAMOS_DOCTOR_PYTHON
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

# 3. Standard Windows installs, Windows Registry, and uv/pyenv/scoop managed runtimes (non-recursive)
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
        "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe",
        "$env:ProgramFiles\Python3*\python.exe",
        "C:\Python3*\python.exe",
        "$env:APPDATA\uv\python\cpython-3*\python.exe",
        "$env:LOCALAPPDATA\uv\python\cpython-3*\python.exe",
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
    [Console]::Error.WriteLine('Error: Python 3.9+ not found. Install Python from https://python.org, set STEAMOS_DOCTOR_PYTHON, or run with python.exe -m steamos_doctor.')
    exit 2
}

$oldPyPath = $env:PYTHONPATH
$env:PYTHONPATH = if ($oldPyPath) { "$scriptDir;$oldPyPath" } else { $scriptDir }
try {
    & $pyExe @pyPrefix -m steamos_doctor @args
    exit $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $oldPyPath
}
