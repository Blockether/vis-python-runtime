#requires -Version 7.3
# Build the Vis session package from the local Windows runtime and run its session
# worker: Python evaluation, TLS, state transfer and output limits.
[CmdletBinding()]
param()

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
$tree = Join-Path $repo "generated/prebuilds/$($target.Platform)"
$package = Join-Path $repo 'target/session-package'
if (-not (Test-Path -LiteralPath (Join-Path $tree 'vispython.dll') -PathType Leaf)) {
    throw "Build the runtime first: missing vispython.dll in $tree"
}
if (Test-Path -LiteralPath $package) { Remove-Item -LiteralPath $package -Recurse -Force }

# build-package.py needs no POSIX shell. Run it with the native interpreter of the
# runtime, so an arm64 host does not run an emulated x64 shell.
$python = Join-Path $tree 'python/python.exe'
$saved = @{}
foreach ($name in @('PYTHON', 'VIS_PYTHON_PACKAGE_NATIVE_TREE', 'JAVA_HOME', 'VIS_PYTHON_SESSION_PACKAGE')) {
    $saved[$name] = [System.Environment]::GetEnvironmentVariable($name)
}
Push-Location $repo
try {
    & cargo test --locked --manifest-path native/session-worker/Cargo.toml
    # Stage the package as Vis does: no PYTHON, so the package interpreter, and no JDK.
    $env:PYTHON = $null
    $env:VIS_PYTHON_PACKAGE_NATIVE_TREE = $tree
    $env:JAVA_HOME = '/nonexistent'
    & $python build-package.py $target.Platform $package
    $env:JAVA_HOME = $saved['JAVA_HOME']

    $worker = Join-Path $package 'vis-python-session.exe'
    $bytes = [System.IO.File]::ReadAllBytes($worker)
    $header = [System.BitConverter]::ToInt32($bytes, 0x3C)
    if ([System.BitConverter]::ToUInt16($bytes, $header + 4) -ne $target.Machine) {
        throw "The session worker is not a $($target.Platform) image"
    }
    $env:VIS_PYTHON_SESSION_PACKAGE = $package
    & clojure -M:test -v com.blockether.vis-python-runtime.worker-test/session-package-test |
        Tee-Object -Variable log
    if ($LASTEXITCODE -ne 0) { throw "Session package test failed: $LASTEXITCODE" }
    $text = $log -join "`n"
    if ($text -notmatch 'Ran 1 tests' -or $text -match 'SKIP') { throw 'The session package test did not run' }
}
finally {
    foreach ($name in $saved.Keys) { [System.Environment]::SetEnvironmentVariable($name, $saved[$name]) }
    Pop-Location
}
