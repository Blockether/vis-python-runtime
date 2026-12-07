#requires -Version 7.3
[CmdletBinding()]
param([string]$EnvironmentFile = $env:GITHUB_ENV)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

if ([string]::IsNullOrWhiteSpace($EnvironmentFile) -or
        -not [System.IO.Path]::IsPathRooted($EnvironmentFile)) {
    throw 'An absolute GitHub environment file path is required.'
}

# Use the native toolchain of the host: x64 on x64, arm64 on arm64.
$architecture = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture
$toolchain = switch ($architecture) {
    'X64' { @{ Arch = 'x64'; Component = 'Microsoft.VisualStudio.Component.VC.Tools.x86.x64' } }
    'Arm64' { @{ Arch = 'arm64'; Component = 'Microsoft.VisualStudio.Component.VC.Tools.ARM64' } }
    default { throw "Unsupported Windows architecture: $architecture" }
}
$arch = $toolchain.Arch

$before = [System.Environment]::GetEnvironmentVariables('Process')
$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio/Installer/vswhere.exe'
$installations = @(& $vswhere -latest -products '*' `
    -requires $toolchain.Component -property installationPath)
if ($LASTEXITCODE -ne 0 -or $installations.Count -ne 1 -or
        [string]::IsNullOrWhiteSpace($installations[0])) {
    throw "Visual Studio with the $arch C++ toolchain was not found."
}

$installation = $installations[0].Trim()
Import-Module (Join-Path $installation 'Common7/Tools/Microsoft.VisualStudio.DevShell.dll')
Enter-VsDevShell -VsInstallPath $installation -SkipAutomaticLocation `
    -DevCmdArguments "-arch=$arch -host_arch=$arch"
if ($env:VSCMD_ARG_TGT_ARCH -ne $arch -or $env:VSCMD_ARG_HOST_ARCH -ne $arch) {
    throw "Visual Studio did not activate the requested $arch toolchain."
}
foreach ($tool in @('cl.exe', 'link.exe')) {
    $command = Get-Command $tool -CommandType Application
    if (-not $command.Source.StartsWith($installation + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "The selected $tool is not from the activated Visual Studio installation."
    }
}

# Export only changes made by DevShell, never the ambient CI environment.
$changes = [System.Collections.Generic.List[string]]::new()
foreach ($entry in [System.Environment]::GetEnvironmentVariables('Process').GetEnumerator()) {
    if ($before[$entry.Key] -ceq $entry.Value) { continue }
    if ($entry.Key -notmatch '^[A-Za-z_][A-Za-z0-9_]*$' -or $entry.Value -match '[\r\n]') {
        throw 'A toolchain environment entry cannot be represented as a single line.'
    }
    $changes.Add("$($entry.Key)=$($entry.Value)")
}
[System.IO.File]::AppendAllLines($EnvironmentFile, $changes, [System.Text.UTF8Encoding]::new($false))
Write-Output "Configured the MSVC $arch build environment."
