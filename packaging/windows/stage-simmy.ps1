<#
.SYNOPSIS
  Stage a clean, 100% PSF-signed Windows x64 runtime of Simmy into a directory
  (used by both build-msi.ps1 and build-portable.ps1).

.DESCRIPTION
  1. Loads pinned PSF-signed embeddable Python 3.13+ URL & SHA-256 from
     packaging/windows/python-embed.json (or uses explicit -PythonUrl/-PythonSha256).
  2. Downloads and verifies the embeddable Python archive against its SHA-256.
  3. Downloads and verifies the pinned Microsoft.Web.WebView2 NuGet package
     from packaging/windows/webview2-loader.json (nupkg_sha256), extracts ONLY
     runtimes/win-x64/native/WebView2Loader.dll into brain\webview2\, and
     verifies the extracted DLL against dll_sha256.
  4. Installs ONLY the 9 pinned pure-Python core dependencies from pyproject.toml
     as binary wheels (--only-binary=:all:) plus the pure-Python `simmy` package.
     Zero local AI runtimes (onnxruntime, faster-whisper, torch, numpy), zero
     Pillow, and zero unsigned `.exe`/`.dll`/`.pyd` binaries are staged.
  5. Strips optional C accelerators (websockets/speedups*.pyd), compiles
     unchecked-hash bytecode with build-machine paths stripped, verifies every
     staged binary passes Smart App Control Authenticode signature validation
     (Python Software Foundation or Microsoft Corporation), and verifies zero
     build-path leaks.
#>
param(
  [string] $StageDir = "",
  [string] $CacheDir = "",
  [string] $Version = "",
  [string] $PythonUrl = "",
  [string] $PythonSha256 = ""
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
$OutDefault = Join-Path $Here "out"
if ([string]::IsNullOrWhiteSpace($CacheDir)) { $CacheDir = $OutDefault }
if ([string]::IsNullOrWhiteSpace($StageDir)) { $StageDir = Join-Path $OutDefault "stage" }
$CacheDir = [System.IO.Path]::GetFullPath($CacheDir)
$StageDir = [System.IO.Path]::GetFullPath($StageDir)

$EmbedSpecPath = Join-Path $Here "python-embed.json"
if ([string]::IsNullOrWhiteSpace($PythonUrl) -or [string]::IsNullOrWhiteSpace($PythonSha256)) {
  $EmbedSpec = Get-Content -LiteralPath $EmbedSpecPath -Raw | ConvertFrom-Json
  if ([string]::IsNullOrWhiteSpace($PythonUrl)) { $PythonUrl = [string]$EmbedSpec.url }
  if ([string]::IsNullOrWhiteSpace($PythonSha256)) { $PythonSha256 = [string]$EmbedSpec.sha256 }
}
if ($PythonSha256 -notmatch '^[0-9a-fA-F]{64}$') {
  throw "Invalid PythonSha256: $PythonSha256"
}

if ([string]::IsNullOrWhiteSpace($Version)) {
  $PyProjectRaw = Get-Content -LiteralPath (Join-Path $Root "pyproject.toml") -Raw
  if ($PyProjectRaw -match '(?m)^version\s*=\s*"(\d+\.\d+\.\d+)"') {
    $Version = $Matches[1]
  } else {
    throw "Could not determine version from pyproject.toml"
  }
}

New-Item -ItemType Directory -Force -Path $CacheDir | Out-Null
if (Test-Path -LiteralPath $StageDir) { Remove-Item -LiteralPath $StageDir -Recurse -Force }
New-Item -ItemType Directory -Force -Path (Join-Path $StageDir "bin"), (Join-Path $StageDir "brain") | Out-Null

Write-Host "1/4 Verifying PSF-signed embeddable Python archive"
$IsEmbedZip = $PythonUrl.ToLowerInvariant().EndsWith(".zip")
$Archive = Join-Path $CacheDir ($(if ($IsEmbedZip) { "python-embed.zip" } else { "python.tar.gz" }))
$ExpectedSha = $PythonSha256.ToUpperInvariant()

if (-not (Test-Path -LiteralPath $Archive -PathType Leaf) -or ((Get-FileHash -Algorithm SHA256 $Archive).Hash -ne $ExpectedSha)) {
  $PrevProgress = $ProgressPreference
  $ProgressPreference = "SilentlyContinue"
  try {
    Invoke-WebRequest -Uri $PythonUrl -OutFile $Archive -UseBasicParsing
  } finally {
    $ProgressPreference = $PrevProgress
  }
}
$ActualSha = (Get-FileHash -Algorithm SHA256 $Archive).Hash
if ($ActualSha -ne $ExpectedSha) {
  throw "Python archive SHA-256 mismatch: got $ActualSha, expected $ExpectedSha"
}

$PyDir = Join-Path $StageDir "brain\python"
if ($IsEmbedZip) {
  New-Item -ItemType Directory -Force -Path $PyDir | Out-Null
  Expand-Archive -Path $Archive -DestinationPath $PyDir -Force
  $PthFile = Get-ChildItem -LiteralPath $PyDir -Filter "python*._pth" -File | Select-Object -First 1
  if (-not $PthFile) { throw "Embeddable Python zip missing python*._pth file" }
  $PthLines = @(Get-Content -LiteralPath $PthFile.FullName | Where-Object { $_ -notmatch '^\s*#\s*import site' -and $_ -notmatch '^\s*Lib\\site-packages\s*$' })
  $PthLines += "Lib\site-packages"
  $PthLines += "import site"
  Set-Content -LiteralPath $PthFile.FullName -Value $PthLines -Encoding ASCII
  New-Item -ItemType Directory -Force -Path (Join-Path $PyDir "Lib\site-packages") | Out-Null
} else {
  tar -xzf $Archive -C (Join-Path $StageDir "brain")
  if ($LASTEXITCODE -ne 0) { throw "Failed to extract Python archive" }
}

$Python = Join-Path $PyDir "python.exe"
$PythonW = Join-Path $PyDir "pythonw.exe"
foreach ($ReqPy in @($Python, $PythonW)) {
  if (-not (Test-Path -LiteralPath $ReqPy -PathType Leaf)) {
    throw "Bundled Python archive is missing $ReqPy"
  }
}
& $Python -I -c "import sys; sys.exit(0 if sys.version_info[:2] >= (3, 11) else 1)"
if ($LASTEXITCODE -ne 0) { throw "Simmy requires Python 3.11 or newer" }

Write-Host "2/4 Staging Microsoft-signed WebView2Loader.dll"
$WebView2SpecPath = Join-Path $Here "webview2-loader.json"
if (-not (Test-Path -LiteralPath $WebView2SpecPath -PathType Leaf)) {
  throw "Missing WebView2 loader manifest: $WebView2SpecPath"
}
$WebView2Spec = Get-Content -LiteralPath $WebView2SpecPath -Raw | ConvertFrom-Json
$WebView2Url = [string]$WebView2Spec.url
$WebView2NupkgSha = ([string]$WebView2Spec.nupkg_sha256).ToUpperInvariant()
$WebView2DllEntry = [string]$WebView2Spec.dll_entry
$WebView2DllSha = ([string]$WebView2Spec.dll_sha256).ToUpperInvariant()

if ([string]::IsNullOrWhiteSpace($WebView2Url) -or -not $WebView2Url.StartsWith("https://")) {
  throw "Invalid WebView2 NuGet URL: $WebView2Url"
}
if ($WebView2NupkgSha -notmatch '^[0-9A-F]{64}$') {
  throw "Invalid WebView2 nupkg_sha256: $WebView2NupkgSha"
}
if ([string]::IsNullOrWhiteSpace($WebView2DllEntry)) {
  throw "Invalid WebView2 dll_entry in webview2-loader.json"
}
if ($WebView2DllSha -notmatch '^[0-9A-F]{64}$') {
  throw "Invalid WebView2 dll_sha256: $WebView2DllSha"
}

$WebView2Nupkg = Join-Path $CacheDir "microsoft.web.webview2.nupkg"
if (-not (Test-Path -LiteralPath $WebView2Nupkg -PathType Leaf) -or ((Get-FileHash -Algorithm SHA256 -LiteralPath $WebView2Nupkg).Hash -ne $WebView2NupkgSha)) {
  $PrevProgress = $ProgressPreference
  $ProgressPreference = "SilentlyContinue"
  try {
    Invoke-WebRequest -Uri $WebView2Url -OutFile $WebView2Nupkg -UseBasicParsing
  } finally {
    $ProgressPreference = $PrevProgress
  }
}
$ActualNupkgSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $WebView2Nupkg).Hash
if ($ActualNupkgSha -ne $WebView2NupkgSha) {
  throw "WebView2 NuGet package SHA-256 mismatch: got $ActualNupkgSha, expected $WebView2NupkgSha"
}

$WebView2Dir = Join-Path $StageDir "brain\webview2"
New-Item -ItemType Directory -Force -Path $WebView2Dir | Out-Null
$WebView2Dll = Join-Path $WebView2Dir "WebView2Loader.dll"

Add-Type -AssemblyName System.IO.Compression.FileSystem
$WebView2Zip = [System.IO.Compression.ZipFile]::OpenRead($WebView2Nupkg)
try {
  $DllZipEntry = $WebView2Zip.GetEntry($WebView2DllEntry)
  if ($null -eq $DllZipEntry) {
    $DllZipEntry = $WebView2Zip.Entries | Where-Object { $_.FullName -ieq $WebView2DllEntry } | Select-Object -First 1
  }
  if ($null -eq $DllZipEntry) {
    throw "WebView2 NuGet package missing required entry: $WebView2DllEntry"
  }
  [System.IO.Compression.ZipFileExtensions]::ExtractToFile($DllZipEntry, $WebView2Dll, $true)
} finally {
  $WebView2Zip.Dispose()
}

if (-not (Test-Path -LiteralPath $WebView2Dll -PathType Leaf)) {
  throw "Failed to extract WebView2Loader.dll to $WebView2Dll"
}
$ActualDllSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $WebView2Dll).Hash
if ($ActualDllSha -ne $WebView2DllSha) {
  throw "WebView2Loader.dll SHA-256 mismatch: got $ActualDllSha, expected $WebView2DllSha"
}

Write-Host "3/4 Installing pinned core wheels + pure-Python simmy ($Version)"
$ReqFile = Join-Path $CacheDir "core-requirements.txt"
$ExtractDepsPy = "import pathlib, sys, tomllib; deps = tomllib.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))['project']['dependencies']; assert deps; pathlib.Path(sys.argv[2]).write_text('\n'.join(deps) + '\n', encoding='utf-8')"
& $Python -I -B -c $ExtractDepsPy (Join-Path $Root "pyproject.toml") $ReqFile
if ($LASTEXITCODE -ne 0) { throw "Failed to extract pinned core dependencies from pyproject.toml" }

$SitePackages = Join-Path $PyDir "Lib\site-packages"
$PyVer = (& $Python -I -B -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')").Trim()
$UvCmd = Get-Command -Name "uv" -ErrorAction SilentlyContinue
if ($UvCmd) {
  & $UvCmd.Source pip install --target $SitePackages --python-version $PyVer --only-binary :all: -r $ReqFile
  if ($LASTEXITCODE -ne 0) { throw "uv pip install of core dependencies failed" }
} else {
  $HostPy = Get-Command -Name "python" -ErrorAction SilentlyContinue
  if (-not $HostPy) { throw "Staging embeddable Python requires uv or host python with pip" }
  & $HostPy.Source -m pip install --disable-pip-version-check --no-cache-dir --no-compile --only-binary=:all: --python-version $PyVer --target $SitePackages -r $ReqFile
  if ($LASTEXITCODE -ne 0) { throw "pip install of core dependencies failed" }
}

Copy-Item -Recurse -Force (Join-Path $Root "src\simmy") (Join-Path $SitePackages "simmy")
$DistInfo = Join-Path $SitePackages "simmy-$Version.dist-info"
New-Item -ItemType Directory -Force -Path $DistInfo | Out-Null
Set-Content -LiteralPath (Join-Path $DistInfo "METADATA") -Encoding UTF8 -Value @(
  "Metadata-Version: 2.1",
  "Name: simmy",
  "Version: $Version",
  "Summary: Simmy - open-source, strictly INR 0, real-time Windows 11 desktop AI assistant powered by Google Gemini Live"
)
Set-Content -LiteralPath (Join-Path $DistInfo "INSTALLER") -Encoding ASCII -Value "simmy-installer"
$BinInSite = Join-Path $SitePackages "bin"
if (Test-Path -LiteralPath $BinInSite) { Remove-Item -LiteralPath $BinInSite -Recurse -Force }
# Remove unused third-party helper executables from site-packages (e.g. pywin32's
# Pythonwin.exe / pythonservice.exe) so the bundle ships strictly PSF-signed
# python.exe and pythonw.exe with zero unsigned executables.
Get-ChildItem -LiteralPath $SitePackages -Recurse -Filter "*.exe" -File | Remove-Item -Force

# Strip optional C accelerator websockets/speedups*.pyd so websockets falls back
# automatically to its pure-Python implementation (zero unsigned .pyd binaries).
$WebsocketsDir = Join-Path $SitePackages "websockets"
if (Test-Path -LiteralPath $WebsocketsDir -PathType Container) {
  Get-ChildItem -LiteralPath $WebsocketsDir -Recurse -Filter "speedups*.pyd" -File | Remove-Item -Force
}

Write-Host "4/4 Compiling neutral bytecode, staging launchers, and verifying integrity"
Get-ChildItem -LiteralPath $SitePackages -Recurse -Filter "direct_url.json" | Remove-Item -Force
$ScriptsDir = Join-Path $PyDir "Scripts"
if (Test-Path -LiteralPath $ScriptsDir) { Remove-Item -LiteralPath $ScriptsDir -Recurse -Force }
Get-ChildItem -LiteralPath $PyDir -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force

& $Python -I -B -m compileall -q -f -j 0 --invalidation-mode unchecked-hash -s $PyDir -p "brain\python" (Join-Path $PyDir "Lib")
if ($LASTEXITCODE -ne 0) { throw "compileall failed" }

& $Python -I -B -c "import simmy, simmy.win_host, simmy.cli, websockets.frames, simmy.win_webview2, simmy.win_dcomp, simmy.win_audio, simmy.win_uia, simmy.win_capture, sys; print('staged', simmy.__name__, simmy.__version__, sys.version.split()[0])"
if ($LASTEXITCODE -ne 0) { throw "Staged simmy package failed import check" }

& $Python -I -B -c "import importlib.util, sys; bad = [m for m in ('onnxruntime', 'onnx_asr', 'faster_whisper', 'ctranslate2', 'numpy', 'torch', 'PIL', 'pillow', 'starlette', 'uvicorn') if importlib.util.find_spec(m) is not None]; print('forbidden:', bad) if bad else None; sys.exit(1 if bad else 0)"
if ($LASTEXITCODE -ne 0) { throw "Forbidden packages (local AI runtimes, Pillow, or server-only wheels) were staged" }

$SrcIcon = Join-Path $Root "assets\simmy.ico"
if (-not (Test-Path -LiteralPath $SrcIcon -PathType Leaf)) {
  throw "Required application icon is missing: $SrcIcon"
}
Copy-Item -LiteralPath $SrcIcon -Destination (Join-Path $StageDir "simmy.ico")
Copy-Item -LiteralPath (Join-Path $Here "simmy.cmd") -Destination (Join-Path $StageDir "bin\simmy.cmd")
Copy-Item -LiteralPath (Join-Path $Here "simmy-brain.cmd") -Destination (Join-Path $StageDir "simmy-brain.cmd")
Copy-Item -LiteralPath (Join-Path $Root "LICENSE") -Destination (Join-Path $StageDir "LICENSE.txt")
$NoticesSrc = Join-Path $Root "THIRD_PARTY_NOTICES.md"
if (Test-Path -LiteralPath $NoticesSrc -PathType Leaf) {
  Copy-Item -LiteralPath $NoticesSrc -Destination (Join-Path $StageDir "THIRD_PARTY_NOTICES.txt")
}

# Verify ZERO unsigned custom executables exist (only PSF-signed python.exe / pythonw.exe).
$UnexpectedExes = @(Get-ChildItem -LiteralPath $StageDir -Recurse -Filter "*.exe" -File | Where-Object { $_.Name -notin @("python.exe", "pythonw.exe") })
if ($UnexpectedExes.Count -gt 0) {
  $Names = ($UnexpectedExes | ForEach-Object { $_.FullName }) -join ", "
  throw "Unexpected .exe binaries in staged Smart-App-Control-clean bundle: $Names"
}

# Strict Smart App Control (SAC) Enforce Authenticode Gate:
# 1. Verify ZERO .pyd or .dll files exist anywhere inside site-packages (pure-Python wheels only) or bin\.
$NativeInSite = @(Get-ChildItem -LiteralPath $SitePackages -Recurse -File | Where-Object { $_.Name -like "*.pyd" -or $_.Name -like "*.dll" })
if ($NativeInSite.Count -gt 0) {
  $Names = ($NativeInSite | ForEach-Object { $_.FullName }) -join ", "
  throw "Unsigned native binaries (*.pyd, *.dll) are forbidden in site-packages: $Names"
}
$BinDir = Join-Path $StageDir "bin"
$NativeInBin = @(Get-ChildItem -LiteralPath $BinDir -Recurse -File | Where-Object { $_.Name -like "*.pyd" -or $_.Name -like "*.dll" })
if ($NativeInBin.Count -gt 0) {
  $Names = ($NativeInBin | ForEach-Object { $_.FullName }) -join ", "
  throw "Native binaries (*.pyd, *.dll) are forbidden in bin\: $Names"
}

# 2. Verify EVERY *.exe, *.dll, and *.pyd binary anywhere inside $StageDir has a valid
#    Authenticode signature issued to Python Software Foundation or Microsoft Corporation.
$AllBinaries = @(Get-ChildItem -LiteralPath $StageDir -Recurse -File | Where-Object { $_.Name -like "*.exe" -or $_.Name -like "*.dll" -or $_.Name -like "*.pyd" })
if ($AllBinaries.Count -eq 0) {
  throw "SAC Authenticode gate failed: no *.exe, *.dll, or *.pyd binaries found in $StageDir"
}
foreach ($Bin in $AllBinaries) {
  $Sig = Get-AuthenticodeSignature -FilePath $Bin.FullName
  $Subject = if ($null -ne $Sig.SignerCertificate) { [string]$Sig.SignerCertificate.Subject } else { "<none>" }
  $TrustedSigner = $Subject -match '(?i)(?:^|,\s*)O=(?:Python Software Foundation|Microsoft Corporation)(?:,|$)'
  if ($Sig.Status -ne "Valid" -or -not $TrustedSigner) {
    throw "SAC Authenticode gate failed for $($Bin.FullName): Status=$($Sig.Status), Signer=$Subject"
  }
}
Write-Host "SAC Authenticode gate passed: verified $($AllBinaries.Count) signed binaries (*.exe, *.dll, *.pyd)"

# Ensure zero build-machine paths leaked into Simmy's own staged files.
$Needles = @($Root, $StageDir) | ForEach-Object { $_; $_.Replace('\', '/') } | Select-Object -Unique
$SitePrefix = $SitePackages + "\"
$Ours = Get-ChildItem -LiteralPath $StageDir -Recurse -File | Where-Object {
  -not $_.FullName.StartsWith($SitePrefix, [System.StringComparison]::OrdinalIgnoreCase) -or
  $_.FullName.Substring($SitePrefix.Length) -match '^simmy([\\/]|-)'
}
$Hits = $Ours | Select-String -SimpleMatch -Pattern $Needles -List
if ($Hits) {
  $Hits | ForEach-Object { Write-Host "build path leak: $($_.Path)" }
  throw "Build-machine paths left in staged Simmy package"
}

Write-Host "Staged clean PSF-signed Simmy $Version in $StageDir"
