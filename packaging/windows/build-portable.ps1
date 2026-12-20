<#
.SYNOPSIS
  Build the zero-install portable Windows 11 x64 ZIP archive of Simmy
  (100% PSF-signed Python runtime, zero unsigned .exe binaries).

.EXAMPLE
  pwsh packaging/windows/build-portable.ps1 -Version 0.2.0
#>
param(
  [string] $Version = "",
  [string] $PythonUrl = "",
  [string] $PythonSha256 = "",
  [string] $OutDir = "",
  [string] $ReuseStageDir = ""
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$Here = $PSScriptRoot
$Root = (Resolve-Path (Join-Path $Here "..\..")).Path
if ([string]::IsNullOrWhiteSpace($OutDir)) { $OutDir = Join-Path $Here "out" }

if ([string]::IsNullOrWhiteSpace($Version)) {
  $PyProjectRaw = Get-Content -LiteralPath (Join-Path $Root "pyproject.toml") -Raw
  if ($PyProjectRaw -match '(?m)^version\s*=\s*"(\d+\.\d+\.\d+)"') {
    $Version = $Matches[1]
  } else {
    throw "Could not determine version from pyproject.toml"
  }
}

$PortableStage = Join-Path $OutDir "portable-stage"
if (Test-Path -LiteralPath $PortableStage) { Remove-Item -LiteralPath $PortableStage -Recurse -Force }

if (-not [string]::IsNullOrWhiteSpace($ReuseStageDir) -and (Test-Path -LiteralPath $ReuseStageDir -PathType Container)) {
  Write-Host "Copying pre-staged Simmy runtime from $ReuseStageDir"
  Copy-Item -Path $ReuseStageDir -Destination $PortableStage -Recurse -Force
} else {
  & (Join-Path $Here "stage-simmy.ps1") -StageDir $PortableStage -CacheDir $OutDir -Version $Version -PythonUrl $PythonUrl -PythonSha256 $PythonSha256
}

# Root double-click launcher for portable users
$RootLauncher = @'
@echo off
setlocal
call "%~dp0bin\simmy.cmd" %*
exit /b %ERRORLEVEL%
'@
Set-Content -LiteralPath (Join-Path $PortableStage "Simmy.cmd") -Value $RootLauncher -Encoding ASCII

$ReadmeText = @"
Simmy $Version (Windows 11 x64 Portable)
========================================

100% PSF-signed Python runtime — zero admin elevation, zero local AI weights.

Quick Start:
1. Set your free Google AI Studio API key (strictly INR 0, no billing required)
   from https://aistudio.google.com/apikey in PowerShell once:

     [Environment]::SetEnvironmentVariable("GEMINI_API_KEY", "<your-key>", "User")

2. Double-click Simmy.cmd (or run bin\simmy.cmd in PowerShell).
3. Press Ctrl + Shift + Space anytime to summon or hide Simmy.

CLI commands:
  bin\simmy.cmd doctor
  bin\simmy.cmd --version

Website & docs: https://himanshupathak2725.github.io/simmy/
Repository:     https://github.com/HimanshuPathak2725/simmy
"@
Set-Content -LiteralPath (Join-Path $PortableStage "README.txt") -Value $ReadmeText -Encoding UTF8

$ZipPath = Join-Path $OutDir "Simmy-$Version-x64-portable.zip"
if (Test-Path -LiteralPath $ZipPath) { Remove-Item -LiteralPath $ZipPath -Force }

Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory($PortableStage, $ZipPath, [System.IO.Compression.CompressionLevel]::Optimal, $false)

$Hash = (Get-FileHash -Algorithm SHA256 $ZipPath).Hash.ToLowerInvariant()
Write-Host "Built:  $ZipPath"
Write-Host "SHA256: $Hash"
