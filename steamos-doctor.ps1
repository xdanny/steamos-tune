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
    try {
        & $exe @prefixArgs -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

$pyExe = $null
$pyPrefix = @()

foreach ($probe in @(
    @{ Name = 'py';      Prefix = @('-3') },
    @{ Name = 'python3'; Prefix = @() },
    @{ Name = 'python';  Prefix = @() }
)) {
    $cmd = Get-Command $probe.Name -ErrorAction SilentlyContinue
    if ($cmd -and (Test-Python39 $cmd.Source $probe.Prefix)) {
        $pyExe = $cmd.Source
        $pyPrefix = $probe.Prefix
        break
    }
}

if (-not $pyExe) {
    [Console]::Error.WriteLine('Error: Python 3.9+ not found in PATH. Install Python from https://python.org or run with python.exe -m steamos_doctor.')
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
