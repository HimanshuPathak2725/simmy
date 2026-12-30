<#
.SYNOPSIS
  Build a Microsoft Store-ready Windows 10/11 x64 MSIX package for Simmy
  (100% PSF + Microsoft signed runtime, zero unsigned native binaries).

.DESCRIPTION
  1. Stages (or reuses) the verified runtime via stage-simmy.ps1.
  2. Renders AppxManifest.xml using Partner Center Package Identity values
     (or safe dev defaults for local verification).
  3. Copies Store visual assets from packaging/windows/msix-assets/ into Assets\.
  4. Locates installed Windows SDK makeappx.exe, or downloads and SHA-256-verifies
     the pinned Microsoft.Windows.SDK.BuildTools NuGet package automatically.
  5. Packs Simmy-<Version>-x64.msix ready for Microsoft Store upload.
     (Microsoft Store signs uploaded MSIX packages automatically for free.
      Pass -SelfSign only when testing local sideloading on your own PC.)

.EXAMPLE
  # Build for Microsoft Store upload (replace with your exact Partner Center values):
  powershell -ExecutionPolicy Bypass -File packaging\windows\build-msix.ps1 `
    -IdentityName "12345HimanshuPathak.Simmy" `
    -Publisher "CN=XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX" `
    -PublisherDisplayName "Himanshu Pathak" `
    -DisplayName "Simmy"
#>
param(
  [string] $Version = "",
  [string] $IdentityName = "HimanAndCo.SimmyDesktop",
  [string] $Publisher = "CN=1198D44F-F93E-4ED4-AEED-121DF94FBEDF",
  [string] $PublisherDisplayName = "HimanAndCo.",
  [string] $DisplayName = "Simmy Desktop",
  [string] $PythonUrl = "",
  [string] $PythonSha256 = "",
  [string] $OutDir = "",
  [string] $ReuseStageDir = "",
  [switch] $SelfSign
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

try {
  [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {
  # Managed automatically on modern .NET runtimes.
}

$Here = $PSScriptRoot
$Root = (Resolve-Path (Join-Path $Here "..\..")).Path
if ([string]::IsNullOrWhiteSpace($OutDir)) { $OutDir = Join-Path $Here "out" }
$OutDir = [System.IO.Path]::GetFullPath($OutDir)
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

if ([string]::IsNullOrWhiteSpace($Version)) {
  $PyProjectRaw = Get-Content -LiteralPath (Join-Path $Root "pyproject.toml") -Raw
  if ($PyProjectRaw -match '(?m)^version\s*=\s*"(\d+\.\d+\.\d+)"') {
    $Version = $Matches[1]
  } else {
    throw "Could not determine version from pyproject.toml"
  }
}

# MSIX requires a 4-part version (Major.Minor.Build.Revision)
$MsixVersion = if ($Version -match '^\d+\.\d+\.\d+\.\d+$') { $Version } else { "$Version.0" }

function Resolve-SdkTool {
  param(
    [Parameter(Mandatory = $true)] [string] $ToolName,
    [Parameter(Mandatory = $true)] [string] $CacheRoot
  )
  # 1. Check installed Windows 10/11 SDK kits first (e.g. GitHub Actions windows-latest)
  $Installed = Get-ChildItem "C:\Program Files (x86)\Windows Kits\10\bin\*\x64\$ToolName" -ErrorAction SilentlyContinue |
    Sort-Object FullName -Descending | Select-Object -First 1
  if ($Installed -and (Test-Path -LiteralPath $Installed.FullName -PathType Leaf)) {
    return $Installed.FullName
  }

  # 2. Fall back to pinned Microsoft.Windows.SDK.BuildTools NuGet package
  $SpecPath = Join-Path $Here "sdk-buildtools.json"
  if (-not (Test-Path -LiteralPath $SpecPath -PathType Leaf)) {
    throw "Missing SDK buildtools manifest: $SpecPath"
  }
  $Spec = Get-Content -LiteralPath $SpecPath -Raw | ConvertFrom-Json
  $ToolsDir = Join-Path $CacheRoot ("sdk-tools-" + [string]$Spec.version)
  $ToolPath = Join-Path $ToolsDir $ToolName
  if (Test-Path -LiteralPath $ToolPath -PathType Leaf) {
    return $ToolPath
  }

  $NupkgPath = Join-Path $CacheRoot ("sdk-buildtools-" + [string]$Spec.version + ".nupkg")
  $ExpectedSha = ([string]$Spec.nupkg_sha256).ToUpperInvariant()
  if (-not (Test-Path -LiteralPath $NupkgPath -PathType Leaf) -or ((Get-FileHash -Algorithm SHA256 -LiteralPath $NupkgPath).Hash -ne $ExpectedSha)) {
    Write-Host "Downloading pinned Microsoft.Windows.SDK.BuildTools $($Spec.version)..."
    $PrevProg = $ProgressPreference
    $ProgressPreference = "SilentlyContinue"
    try {
      Invoke-WebRequest -Uri ([string]$Spec.url) -OutFile $NupkgPath -UseBasicParsing
    } finally {
      $ProgressPreference = $PrevProg
    }
  }
  $ActualSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $NupkgPath).Hash.ToUpperInvariant()
  if ($ActualSha -ne $ExpectedSha) {
    throw "SDK BuildTools SHA-256 mismatch: got $ActualSha, expected $ExpectedSha"
  }

  New-Item -ItemType Directory -Force -Path $ToolsDir | Out-Null
  Add-Type -AssemblyName System.IO.Compression.FileSystem
  $Prefix = [string]$Spec.bin_prefix
  $Zip = [System.IO.Compression.ZipFile]::OpenRead($NupkgPath)
  try {
    foreach ($Entry in $Zip.Entries) {
      if ($Entry.FullName.StartsWith($Prefix, [System.StringComparison]::OrdinalIgnoreCase) -and -not [string]::IsNullOrWhiteSpace($Entry.Name)) {
        $Rel = $Entry.FullName.Substring($Prefix.Length)
        if ($Rel.Contains("/") -or $Rel.Contains("\")) { continue }
        $Dest = Join-Path $ToolsDir $Rel
        [System.IO.Compression.ZipFileExtensions]::ExtractToFile($Entry, $Dest, $true)
      }
    }
  } finally {
    $Zip.Dispose()
  }

  if (-not (Test-Path -LiteralPath $ToolPath -PathType Leaf)) {
    throw "Failed to extract $ToolName from Microsoft.Windows.SDK.BuildTools"
  }
  return $ToolPath
}

function Escape-XmlAttr {
  param([Parameter(Mandatory = $true)] [string] $Value)
  return [System.Security.SecurityElement]::Escape($Value)
}

# 1. Stage runtime (reuse pre-staged directory when provided)
$MsixStage = Join-Path $OutDir "msix-stage"
if (Test-Path -LiteralPath $MsixStage) {
  Remove-Item -LiteralPath $MsixStage -Recurse -Force
}

if (-not [string]::IsNullOrWhiteSpace($ReuseStageDir) -and (Test-Path -LiteralPath $ReuseStageDir -PathType Container)) {
  Write-Host "Copying pre-staged Simmy runtime from $ReuseStageDir"
  Copy-Item -Path $ReuseStageDir -Destination $MsixStage -Recurse -Force
} else {
  & (Join-Path $Here "stage-simmy.ps1") -StageDir $MsixStage -CacheDir $OutDir -Version $Version -PythonUrl $PythonUrl -PythonSha256 $PythonSha256
}

# 2. Copy MSIX visual assets (excluding Store listing-only 300x300 icon)
$SrcAssets = Join-Path $Here "msix-assets"
if (-not (Test-Path -LiteralPath $SrcAssets -PathType Container)) {
  throw "Missing MSIX visual assets folder: $SrcAssets"
}
$DestAssets = Join-Path $MsixStage "Assets"
New-Item -ItemType Directory -Force -Path $DestAssets | Out-Null
Get-ChildItem -LiteralPath $SrcAssets -Filter "*.png" -File | Where-Object { $_.Name -ne "StoreAppIcon-300x300.png" } | ForEach-Object {
  Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $DestAssets $_.Name) -Force
}

# 3. Render AppxManifest.xml
$ManifestTemplatePath = Join-Path $Here "AppxManifest.xml"
$ManifestXml = Get-Content -LiteralPath $ManifestTemplatePath -Raw
$ManifestXml = $ManifestXml.Replace("__IDENTITY_NAME__", (Escape-XmlAttr $IdentityName))
$ManifestXml = $ManifestXml.Replace("__PUBLISHER__", (Escape-XmlAttr $Publisher))
$ManifestXml = $ManifestXml.Replace("__PUBLISHER_DISPLAY_NAME__", (Escape-XmlAttr $PublisherDisplayName))
$ManifestXml = $ManifestXml.Replace("__DISPLAY_NAME__", (Escape-XmlAttr $DisplayName))
$ManifestXml = $ManifestXml.Replace("__VERSION__", (Escape-XmlAttr $MsixVersion))

$DestManifest = Join-Path $MsixStage "AppxManifest.xml"
[System.IO.File]::WriteAllText($DestManifest, $ManifestXml, (New-Object System.Text.UTF8Encoding($false)))

# Validate rendered XML well-formedness
[void]([xml](Get-Content -LiteralPath $DestManifest -Raw))

# 4. Generate a single resources.pri via Microsoft makepri.exe (required by Store for scale/targetsize icons)
$MakePri = Resolve-SdkTool -ToolName "makepri.exe" -CacheRoot $OutDir
$PriConfig = Join-Path $OutDir "priconfig.xml"
$PriRoot = Join-Path $OutDir "pri-root"
$PriOut = Join-Path $MsixStage "resources.pri"
if (Test-Path -LiteralPath $PriConfig) { Remove-Item -LiteralPath $PriConfig -Force }
if (Test-Path -LiteralPath $PriRoot) { Remove-Item -LiteralPath $PriRoot -Recurse -Force }
if (Test-Path -LiteralPath $PriOut) { Remove-Item -LiteralPath $PriOut -Force }
Get-ChildItem -LiteralPath $MsixStage -Filter "resources.*.pri" -File -ErrorAction SilentlyContinue | Remove-Item -Force

# Stage a clean pri-root containing only Assets\ so makepri.exe indexes only
# visual assets (excluding brain\ and bin\) and emits zero PRI249 warnings.
$PriRootAssets = Join-Path $PriRoot "Assets"
New-Item -ItemType Directory -Force -Path $PriRootAssets | Out-Null
Get-ChildItem -LiteralPath $DestAssets -File | ForEach-Object {
  Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $PriRootAssets $_.Name) -Force
}

Write-Host "Generating resources.pri with $MakePri..."
& $MakePri createconfig /cf $PriConfig /dq en-US /o | Out-Null
if ($LASTEXITCODE -ne 0) {
  throw "makepri.exe createconfig failed with exit code $LASTEXITCODE"
}

# Remove <packaging> auto-split rules so only one single resources.pri is
# generated (no resources.scale-200.pri split file).
$PriXml = [xml](Get-Content -LiteralPath $PriConfig -Raw)
$PackagingNode = $PriXml.SelectSingleNode("/resources/packaging")
if ($null -ne $PackagingNode) {
  [void]$PackagingNode.ParentNode.RemoveChild($PackagingNode)
}
$PriXml.Save($PriConfig)

try {
  & $MakePri new /pr $PriRoot /cf $PriConfig /mn $DestManifest /of $PriOut /o
  if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $PriOut -PathType Leaf)) {
    throw "makepri.exe new failed with exit code $LASTEXITCODE"
  }
} finally {
  if (Test-Path -LiteralPath $PriRoot) {
    Remove-Item -LiteralPath $PriRoot -Recurse -Force
  }
}

$SplitPri = @(Get-ChildItem -LiteralPath $MsixStage -Filter "resources.*.pri" -File -ErrorAction SilentlyContinue)
if ($SplitPri.Count -gt 0) {
  $SplitNames = ($SplitPri | ForEach-Object { $_.Name }) -join ", "
  throw "Unexpected split PRI file(s) generated: $SplitNames"
}

# 5. Pack with Microsoft makeappx.exe
$MakeAppx = Resolve-SdkTool -ToolName "makeappx.exe" -CacheRoot $OutDir
$MsixPath = Join-Path $OutDir "Simmy-$Version-x64.msix"
if (Test-Path -LiteralPath $MsixPath) { Remove-Item -LiteralPath $MsixPath -Force }

Write-Host "Packing MSIX with $MakeAppx..."
& $MakeAppx pack /d $MsixStage /p $MsixPath /o
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $MsixPath -PathType Leaf)) {
  throw "makeappx.exe failed with exit code $LASTEXITCODE"
}

if ($SelfSign) {
  $SignTool = Resolve-SdkTool -ToolName "signtool.exe" -CacheRoot $OutDir
  $Cert = Get-ChildItem Cert:\CurrentUser\My | Where-Object { $_.Subject -eq $Publisher -and $_.HasPrivateKey } | Select-Object -First 1
  if (-not $Cert) {
    Write-Host "Creating local self-signed test certificate for $Publisher..."
    $Cert = New-SelfSignedCertificate -Type Custom -Subject $Publisher -KeyUsage DigitalSignature -FriendlyName "Simmy Local MSIX Test" -CertStoreLocation "Cert:\CurrentUser\My" -TextExtension @("2.5.29.37={text}1.3.6.1.5.5.7.3.3", "2.5.29.19={text}")
  }
  & $SignTool sign /fd SHA256 /sha1 $Cert.Thumbprint $MsixPath
  if ($LASTEXITCODE -ne 0) {
    throw "signtool.exe failed with exit code $LASTEXITCODE"
  }
  Write-Host "Self-signed for local sideloading (do NOT upload self-signed cert mismatches to Store; Store signs automatically)." -ForegroundColor Yellow
}

$Hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $MsixPath).Hash.ToLowerInvariant()
$SizeMB = [math]::Round((Get-Item -LiteralPath $MsixPath).Length / 1MB, 2)
Write-Host ""
Write-Host "Built:   $MsixPath ($SizeMB MB)" -ForegroundColor Green
Write-Host "Version: $MsixVersion"
Write-Host "ID:      $IdentityName"
Write-Host "Pub:     $Publisher"
Write-Host "SHA256:  $Hash"
