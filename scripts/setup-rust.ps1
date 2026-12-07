#requires -Version 7.3
# Install the stable Rust toolchain for the native Windows host (x64 or arm64).
# The session worker is built with this toolchain. CI only.
[CmdletBinding()]
param([string]$PathFile = $env:GITHUB_PATH)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

if (-not $IsWindows) { throw 'This setup requires Windows.' }
if ([string]::IsNullOrWhiteSpace($PathFile) -or -not [System.IO.Path]::IsPathRooted($PathFile)) {
    throw 'An absolute GitHub path file is required.'
}
$architecture = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture
$triple = switch ($architecture) {
    'X64' { 'x86_64-pc-windows-msvc' }
    'Arm64' { 'aarch64-pc-windows-msvc' }
    default { throw "Unsupported Windows architecture: $architecture" }
}

$cargoBin = Join-Path $HOME '.cargo/bin'
if (-not (Get-Command rustup -ErrorAction SilentlyContinue)) {
    $rustupInit = Join-Path $env:RUNNER_TEMP 'rustup-init.exe'
    $base = "https://static.rust-lang.org/rustup/dist/$triple/rustup-init.exe"
    Invoke-WebRequest -Uri $base -OutFile $rustupInit
    Invoke-WebRequest -Uri "$base.sha256" -OutFile "$rustupInit.sha256"
    $digest = ((Get-Content -Raw -LiteralPath "$rustupInit.sha256").Trim() -split '\s+')[0]
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $rustupInit).Hash.ToLowerInvariant() -ne $digest) {
        throw 'rustup-init checksum mismatch'
    }
    & $rustupInit -y --no-modify-path --profile minimal --default-host $triple --default-toolchain none
    $env:PATH = "$cargoBin;$env:PATH"
    [System.IO.File]::AppendAllLines($PathFile, [string[]]@($cargoBin), [System.Text.UTF8Encoding]::new($false))
}
# Name the host: a preinstalled rustup can default to an emulated x64 host.
& rustup toolchain install "stable-$triple" --profile minimal
& rustup default "stable-$triple"
$host_triple = ((& rustc -vV) | Where-Object { $_ -like 'host: *' }) -replace '^host: ', ''
if ($host_triple -ne $triple) { throw "rustc host is $host_triple, expected $triple" }
& cargo --version
