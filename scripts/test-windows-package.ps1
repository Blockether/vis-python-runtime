#requires -Version 7.3
# Build the native Windows package and test it with the selected Python.
[CmdletBinding()]
param([string]$Python = 'python')

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
if (-not $IsWindows) { throw 'Windows package tests require Windows.' }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$architecture = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture
$target = switch ($architecture) {
    'X64' { @{ Platform = 'windows-x64'; Machine = 0x8664 } }
    'Arm64' { @{ Platform = 'windows-arm64'; Machine = 0xAA64 } }
    default { throw "Unsupported Windows architecture: $architecture" }
}
$saved = [System.Environment]::GetEnvironmentVariable('VIS_PYTHON_SESSION_PACKAGE')
$savedPython = [System.Environment]::GetEnvironmentVariable('VIS_TEST_PYTHON')
$package = Join-Path ([System.IO.Path]::GetTempPath()) "vis-python-package-$([guid]::NewGuid())"
Push-Location $repo
try {
    $env:VIS_TEST_PYTHON = (& $Python -I -c 'import sys; assert sys.version_info >= (3, 12); print(sys.executable)').Trim()
    & cargo test --locked -j2 --manifest-path native/session-worker/Cargo.toml
    & $Python -I -B build-package.py $target.Platform $package

    $worker = Join-Path $package 'vis-python-session.exe'
    $bytes = [System.IO.File]::ReadAllBytes($worker)
    $header = [System.BitConverter]::ToInt32($bytes, 0x3C)
    if ([System.BitConverter]::ToUInt16($bytes, $header + 4) -ne $target.Machine) {
        throw "The session worker is not a $($target.Platform) image"
    }
    $env:VIS_PYTHON_SESSION_PACKAGE = $package
    & $Python -m pytest test/package_prepare_test.py
}
finally {
    $env:VIS_PYTHON_SESSION_PACKAGE = $saved
    $env:VIS_TEST_PYTHON = $savedPython
    if (Test-Path -LiteralPath $package) { Remove-Item -LiteralPath $package -Recurse -Force }
    Pop-Location
}
