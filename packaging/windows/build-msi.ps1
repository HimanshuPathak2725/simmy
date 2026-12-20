<#
.SYNOPSIS
  Build the per-user Simmy Windows 11 x64 MSI installer (zero UAC admin
  elevation, 100% PSF-signed Python runtime, zero unsigned .exe binaries).

.EXAMPLE
  pwsh packaging/windows/build-msi.ps1

.EXAMPLE
  pwsh packaging/windows/build-msi.ps1 -Version 0.2.0
#>
param(
  [string] $Version = "",
  [string] $PythonUrl = "",
  [string] $PythonSha256 = "",
  [string] $WixVersion = "5.0.2",
  [string] $OutDir = ""
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$Here = $PSScriptRoot
$Root = (Resolve-Path (Join-Path $Here "..\..")).Path
if ([string]::IsNullOrWhiteSpace($OutDir)) { $OutDir = Join-Path $Here "out" }
$Stage = Join-Path $OutDir "stage"

if ([string]::IsNullOrWhiteSpace($Version)) {
  $PyProjectRaw = Get-Content -LiteralPath (Join-Path $Root "pyproject.toml") -Raw
  if ($PyProjectRaw -match '(?m)^version\s*=\s*"(\d+\.\d+\.\d+)"') {
    $Version = $Matches[1]
  } else {
    throw "Could not determine version from pyproject.toml"
  }
}

$WxsPath = Join-Path $Here "Simmy.wxs"
$Wxs = Get-Content -LiteralPath $WxsPath -Raw
if ($Wxs -notmatch 'Scope="perUser"') {
  throw 'Simmy.wxs must specify Scope="perUser" for zero-elevation installation into %LocalAppData%\Programs\Simmy'
}
if ($Wxs -notmatch '<Shortcut\b[^>]*Name="Simmy"[^>]*Target="\[INSTALLFOLDER\]brain\\python\\pythonw\.exe"') {
  throw "MSI Start Menu shortcut must target PSF-signed [INSTALLFOLDER]brain\python\pythonw.exe"
}

& (Join-Path $Here "stage-simmy.ps1") -StageDir $Stage -CacheDir $OutDir -Version $Version -PythonUrl $PythonUrl -PythonSha256 $PythonSha256

Write-Host "Building Simmy-$Version-x64.msi (WiX $WixVersion)"
$Tools = Join-Path $OutDir "tools"
New-Item -ItemType Directory -Force -Path $Tools | Out-Null
$WixExe = Join-Path $Tools "wix.exe"
$WixDir = Join-Path $Tools "wix-$WixVersion"
$Msi = Join-Path $OutDir "Simmy-$Version-x64.msi"
$WixBuildArgs = @(
  "build",
  $WxsPath,
  "-arch", "x64",
  "-d", "Version=$Version",
  "-d", "StageDir=$Stage",
  "-o", $Msi
)

function Find-ExtractedWixDll {
  param([Parameter(Mandatory = $true)] [string] $BaseDir)
  foreach ($Rel in @("tools\net8.0\any\wix.dll", "tools\net6.0\any\wix.dll")) {
    $Candidate = Join-Path $BaseDir $Rel
    if (Test-Path -LiteralPath $Candidate -PathType Leaf) { return $Candidate }
  }
  $ToolsDir = Join-Path $BaseDir "tools"
  if (Test-Path -LiteralPath $ToolsDir -PathType Container) {
    $Found = Get-ChildItem -Path $ToolsDir -Recurse -Filter "wix.dll" -File -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($Found) { return $Found.FullName }
  }
  return $null
}

$WixRunnerExe = $null
$WixDll = Find-ExtractedWixDll -BaseDir $WixDir

if (Test-Path -LiteralPath $WixExe -PathType Leaf) {
  $WixRunnerExe = $WixExe
} elseif (-not $WixDll) {
  $GlobalWix = Get-Command -Name "wix" -ErrorAction SilentlyContinue
  if ($GlobalWix) {
    $GlobalVer = (& $GlobalWix.Source --version 2>$null | Out-String).Trim()
    if ($LASTEXITCODE -eq 0 -and $GlobalVer.StartsWith($WixVersion)) {
      $WixRunnerExe = $GlobalWix.Source
    }
  }
}

if (-not $WixRunnerExe -and -not $WixDll) {
  $DotnetCmd = Get-Command -Name "dotnet" -ErrorAction SilentlyContinue
  if (-not $DotnetCmd) {
    throw "dotnet (.NET SDK or .NET Runtime) is required to run WiX $WixVersion"
  }
  $SdkLines = @(& dotnet --list-sdks 2>$null | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
  if ($LASTEXITCODE -eq 0 -and $SdkLines.Count -gt 0) {
    Write-Host "  Installing WiX $WixVersion via dotnet tool install"
    & dotnet tool install --tool-path $Tools wix --version $WixVersion
    if ($LASTEXITCODE -ne 0) { throw "Failed to install WiX $WixVersion" }
    $WixRunnerExe = $WixExe
  } else {
    Write-Host "  Downloading pinned wix.$WixVersion.nupkg from NuGet"
    $WixVerLower = $WixVersion.ToLowerInvariant()
    $WixNupkgUrl = "https://api.nuget.org/v3-flatcontainer/wix/$WixVerLower/wix.$WixVerLower.nupkg"
    $WixNupkg = Join-Path $Tools "wix.$WixVersion.nupkg"
    $PrevProgress = $ProgressPreference
    $ProgressPreference = "SilentlyContinue"
    try {
      Invoke-WebRequest -Uri $WixNupkgUrl -OutFile $WixNupkg -UseBasicParsing
    } finally {
      $ProgressPreference = $PrevProgress
    }
    if (Test-Path -LiteralPath $WixDir) { Remove-Item -LiteralPath $WixDir -Recurse -Force }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::ExtractToDirectory($WixNupkg, $WixDir)
    $WixDll = Find-ExtractedWixDll -BaseDir $WixDir
    if (-not $WixDll) { throw "Extracted wix.$WixVersion.nupkg is missing wix.dll" }
  }
}

if ($WixRunnerExe) {
  & $WixRunnerExe @WixBuildArgs
} else {
  & dotnet --roll-forward Major $WixDll @WixBuildArgs
}
if ($LASTEXITCODE -ne 0) { throw "wix build failed" }

$Hash = (Get-FileHash -Algorithm SHA256 $Msi).Hash.ToLowerInvariant()
Write-Host "Built:  $Msi"
Write-Host "SHA256: $Hash"
