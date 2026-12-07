#requires -Version 7.3
# Exercise the native Windows runtime boundary.
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
if (-not $IsWindows) { throw 'Windows runtime execution tests require Windows.' }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$architecture = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture
$platform = switch ($architecture) {
    'X64' { 'windows-x64' }
    'Arm64' { 'windows-arm64' }
    default { throw "Unsupported Windows architecture: $architecture" }
}
$runtime = if ($env:VIS_PYTHON_NATIVE_PATH) {
    if (Test-Path -LiteralPath $env:VIS_PYTHON_NATIVE_PATH -PathType Leaf) {
        Split-Path $env:VIS_PYTHON_NATIVE_PATH
    }
    else { $env:VIS_PYTHON_NATIVE_PATH }
}
else { Join-Path $repo "generated/prebuilds/$platform" }
# GraalVM CE has no windows-arm64 build, so that runtime has no native worker image.
$required = @('vispython.dll', 'python/python.exe')
if ($platform -eq 'windows-x64') { $required += 'vis-python-worker.exe' }
foreach ($name in $required) {
    if (-not (Test-Path -LiteralPath (Join-Path $runtime $name) -PathType Leaf)) {
        throw "Windows execution cannot be skipped: missing $name in $runtime"
    }
}
$runtime = (Resolve-Path -LiteralPath $runtime).Path
$namespaces = @(
    'com.blockether.vis-python-runtime-test'
    'com.blockether.vis-python-runtime.native-test'
    'com.blockether.vis-python-runtime.bridge-test'
    'com.blockether.vis-python-runtime.asyncio-test'
    'com.blockether.vis-python-runtime.test-diagnostics-test'
    'com.blockether.vis-python-runtime.host-test'
    'com.blockether.vis-python-runtime.log-test'
    'com.blockether.vis-python-runtime.threads-test'
    'com.blockether.vis-python-runtime.network-capability-test'
    'com.blockether.vis-python-runtime.native-reachability-test'
    'com.blockether.vis-python-runtime.windows-release-test'
    'com.blockether.vis-python-runtime.windows-test'
    'com.blockether.vis-python-runtime.windows-native-test'
)
$testArguments = @()
foreach ($namespace in $namespaces) { $testArguments += @('-n', $namespace) }
$oldRuntime = $env:VIS_PYTHON_NATIVE_PATH
Push-Location $repo
try {
    $env:VIS_PYTHON_NATIVE_PATH = $runtime
    # Isolate the embedded native boundary before the shared-interpreter suites.
    & clojure -M:test:test-diagnostics -n com.blockether.vis-python-runtime.windows-native-test
    if ($LASTEXITCODE -ne 0) { throw "Windows native boundary tests failed: $LASTEXITCODE" }
    # Keep the CLI alias literal: ClojureTools parses splatted alias tokens as filenames.
    & clojure -M:test:test-diagnostics @testArguments
    if ($LASTEXITCODE -ne 0) { throw "Windows runtime tests failed: $LASTEXITCODE" }
}
finally {
    $env:VIS_PYTHON_NATIVE_PATH = $oldRuntime
    Pop-Location
}
