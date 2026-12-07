#requires -Version 7.3
# Build the Windows x64 or arm64 embedding runtime from hash-pinned upstream archives.
# The build is native: it runs on the target architecture with the MSVC tools for it.
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

if (-not $IsWindows) { throw 'This build requires Windows.' }
$architecture = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture
$target = switch ($architecture) {
    'X64' { @{ Platform = 'windows-x64'; Triple = 'x86_64-pc-windows-msvc'; Pin = 'X64'; Msvc = 'x64'; Python = 'win-amd64' } }
    'Arm64' { @{ Platform = 'windows-arm64'; Triple = 'aarch64-pc-windows-msvc'; Pin = 'ARM64'; Msvc = 'arm64'; Python = 'win-arm64' } }
    default { throw "Unsupported Windows architecture: $architecture" }
}
if ($env:VSCMD_ARG_TGT_ARCH -ne $target.Msvc) {
    throw "Open the Visual Studio $($target.Msvc) Native Tools environment (scripts/setup-msvc.ps1) first."
}
$null = Get-Command cl.exe -ErrorAction Stop
$repo = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path

function Read-Pin([string] $Name) {
    $values = @{}
    foreach ($line in Get-Content (Join-Path $repo $Name)) {
        if ($line -match '^([A-Z0-9_]+)="?([^"\r\n]+)"?$') {
            $values[$Matches[1]] = $Matches[2]
        }
    }
    return $values
}

function Get-VerifiedFile([string] $Url, [string] $Destination, [string] $Digest) {
    if ($Digest -notmatch '^[0-9a-f]{64}$') { throw "Invalid SHA-256 pin for $Url" }
    Invoke-WebRequest -Uri $Url -OutFile $Destination
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $Destination).Hash.ToLowerInvariant() -ne $Digest) {
        throw "SHA-256 mismatch for $Url"
    }
}

$pythonPin = Read-Pin '.cpython-version'
$uvPin = Read-Pin '.uv-version'
$out = Join-Path $repo "generated/prebuilds/$($target.Platform)"
$stage = Join-Path $repo ('target/windows-runtime-' + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $stage -Force
try {
    $pythonArchive = Join-Path $stage 'python.tar.gz'
    $pythonName = "cpython-$($pythonPin.CPYTHON_VERSION)%2B$($pythonPin.CPYTHON_RELEASE)-$($target.Triple)-install_only_stripped.tar.gz"
    Get-VerifiedFile -Url "https://github.com/astral-sh/python-build-standalone/releases/download/$($pythonPin.CPYTHON_RELEASE)/$pythonName" `
        -Destination $pythonArchive -Digest $pythonPin["CPYTHON_SHA256_WINDOWS_$($target.Pin)"]
    & tar.exe -xzf $pythonArchive -C $stage
    $pythonHome = Join-Path $stage 'python'
    $python = Join-Path $pythonHome 'python.exe'
    & $python -I -c 'import struct, sys, sysconfig; assert struct.calcsize("P") == 8; assert sys.version.split()[0] == sys.argv[1]; assert sysconfig.get_platform() == sys.argv[2], sysconfig.get_platform(); print(sys.version)' $pythonPin.CPYTHON_VERSION $target.Python

    $uvArchive = Join-Path $stage 'uv.zip'
    Get-VerifiedFile -Url "https://github.com/astral-sh/uv/releases/download/$($uvPin.UV_VERSION)/uv-$($target.Triple).zip" `
        -Destination $uvArchive -Digest $uvPin["UV_SHA256_WINDOWS_$($target.Pin)"]
    Expand-Archive -LiteralPath $uvArchive -DestinationPath (Join-Path $stage 'uv')
    $scripts = Join-Path $pythonHome 'Scripts'
    $null = New-Item -ItemType Directory -Path $scripts -Force
    Copy-Item (Join-Path $stage 'uv/uv.exe') (Join-Path $scripts 'uv.exe')
    $uvVersion = & (Join-Path $scripts 'uv.exe') --version
    if (($uvVersion -split ' \(')[0] -ne "uv $($uvPin.UV_VERSION)") { throw "Unexpected uv version: $uvVersion" }
    $licenses = Join-Path $stage 'licenses'
    $null = New-Item -ItemType Directory -Path $licenses
    foreach ($kind in @('MIT', 'APACHE')) {
        Get-VerifiedFile -Url "https://raw.githubusercontent.com/astral-sh/uv/$($uvPin.UV_VERSION)/LICENSE-$kind" `
            -Destination (Join-Path $licenses "uv-LICENSE-$kind") -Digest $uvPin["UV_SHA256_LICENSE_$kind"]
    }

    $minor = ($pythonPin.CPYTHON_VERSION -split '\.')[0..1] -join ''
    # The stock _overlapped import opens a TCP socket. LPAC allows pipes, not TCP.
    # Rebuild only this extension. Keep the interpreter from the pinned archive.
    $null = Get-Command git.exe -ErrorAction Stop
    $modules = Join-Path $stage 'Modules'
    $null = New-Item -ItemType Directory -Path (Join-Path $modules 'clinic') -Force
    $upstream = "https://raw.githubusercontent.com/python/cpython/v$($pythonPin.CPYTHON_VERSION)/Modules"
    $overlapped = Join-Path $modules 'overlapped.c'
    Get-VerifiedFile -Url "$upstream/overlapped.c" -Destination $overlapped -Digest $pythonPin.CPYTHON_SHA256_OVERLAPPED
    Get-VerifiedFile -Url "$upstream/clinic/overlapped.c.h" -Destination (Join-Path $modules 'clinic/overlapped.c.h') `
        -Digest $pythonPin.CPYTHON_SHA256_OVERLAPPED_CLINIC
    $patch = Join-Path $PSScriptRoot 'windows-overlapped.patch'
    Push-Location $stage
    try { & git.exe apply --whitespace=error $patch }
    finally { Pop-Location }
    $overlappedDll = Join-Path $stage '_overlapped.pyd'
    & cl.exe /nologo /std:c11 /LD /MD /O2 "/I$pythonHome/include" "/I$pythonHome/include/internal" "/Fo$stage/overlapped.obj" "/Fe$overlappedDll" $overlapped /link "/LIBPATH:$pythonHome/libs" "python$minor.lib" ws2_32.lib
    Copy-Item -LiteralPath $overlappedDll -Destination (Join-Path $pythonHome 'DLLs/_overlapped.pyd')
    & $python -I -c 'import asyncio; asyncio.run(asyncio.sleep(0))'

    $library = Join-Path $stage 'vispython.dll'
    & cl.exe /nologo /std:c11 /LD /MD /O2 /W4 /D_CRT_SECURE_NO_WARNINGS "/I$pythonHome/include" "/Fo$stage/vispython.obj" "/Fe$library" (Join-Path $PSScriptRoot 'vispython.c') /link "/LIBPATH:$pythonHome/libs" "python$minor.lib"
    if (-not (Test-Path -LiteralPath $library -PathType Leaf)) { throw 'MSVC produced no vispython.dll' }
    Get-ChildItem -LiteralPath $pythonHome -Directory -Recurse -Filter '__pycache__' |
        Remove-Item -Recurse -Force
    $null = New-Item -ItemType Directory -Path (Split-Path $out) -Force
    if (Test-Path -LiteralPath $out) { Remove-Item -LiteralPath $out -Recurse -Force }
    $null = New-Item -ItemType Directory -Path $out
    Move-Item -LiteralPath $pythonHome -Destination (Join-Path $out 'python')
    Move-Item -LiteralPath $licenses -Destination (Join-Path $out 'licenses')
    Move-Item -LiteralPath $library -Destination (Join-Path $out 'vispython.dll')
    Write-Output (Join-Path $out 'vispython.dll')
}
finally {
    Remove-Item -LiteralPath $stage -Recurse -Force
}
