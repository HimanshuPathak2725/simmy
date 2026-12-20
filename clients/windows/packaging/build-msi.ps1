<#
.SYNOPSIS
  Build the per-user Simmy (built on OpenSkydive) MSI for Windows x64: native
  floating desktop app (simmy-desktop.exe), native Windows client, and bundled
  Gemini-only brain with zero local AI runtimes.

.DESCRIPTION
  1. Stage native binaries either from -PrebuiltDistDir (e.g. dist\) or by
     running cargo build --locked --release with Smart-App-Control-friendly
     release flags (OPT_LEVEL=s, LTO=false, STRIP=debuginfo) and renaming
     openskydive-desktop.exe -> simmy-desktop.exe.
  2. Download and SHA-256 verify a standalone CPython 3.11+
     (python-build-standalone "install_only" archive for x86_64-pc-windows-msvc).
  3. Install ONLY the pinned core dependencies from pyproject.toml as binary
     wheels (pip --only-binary=:all:) plus the local openskydive package
     (--no-deps). Local speech and local AI runtimes (onnxruntime, onnx-asr,
     faster-whisper, ctranslate2, numpy, torch) are never bundled; Simmy uses
     Google Gemini Free Tier over HTTPS/WSS only.
  4. Build out\Simmy-<version>-x64.msi (per-user Scope="perUser" into
     %LocalAppData%\Programs\Simmy, zero UAC elevation required) with pinned
     WiX Toolset 5 (using wix.exe / dotnet tool install when a .NET SDK is
     installed, or pinned NuGet wix.<ver>.nupkg + dotnet wix.dll on .NET
     runtime-only machines).

  It builds a file. It does not sign, upload or publish anything.

.EXAMPLE
  pwsh clients/windows/packaging/build-msi.ps1 -PythonUrl <archive URL> -PythonSha256 <hex>

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File clients/windows/packaging/build-msi.ps1 -PythonUrl <archive URL> -PythonSha256 <hex> -PrebuiltDistDir dist
#>
param(
  [Parameter(Mandatory = $true)] [string] $PythonUrl,
  [Parameter(Mandatory = $true)] [ValidatePattern('^[0-9a-fA-F]{64}$')] [string] $PythonSha256,
  [string] $Version = "0.1.5",
  [string] $WixVersion = "5.0.2",
  [string] $PrebuiltDistDir = ""
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

try {
  [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {
  # Ignore on runtimes where ServicePointManager TLS configuration is managed automatically.
}

$Here = $PSScriptRoot
$Root = (Resolve-Path (Join-Path $Here "..\..\..")).Path
$Out = Join-Path $Here "out"
$Stage = Join-Path $Out "stage"
$CargoHome = if ($env:CARGO_HOME) { $env:CARGO_HOME } else { Join-Path $HOME ".cargo" }

if (Test-Path $Stage) { Remove-Item -Recurse -Force $Stage }
New-Item -ItemType Directory -Force -Path (Join-Path $Stage "bin"), (Join-Path $Stage "brain") | Out-Null

if (-not [string]::IsNullOrWhiteSpace($PrebuiltDistDir)) {
  $ResolvedDist = if ([System.IO.Path]::IsPathRooted($PrebuiltDistDir)) {
    $PrebuiltDistDir
  } elseif (Test-Path -LiteralPath $PrebuiltDistDir -PathType Container) {
    (Resolve-Path -LiteralPath $PrebuiltDistDir).Path
  } else {
    Join-Path $Root $PrebuiltDistDir
  }
  if (-not (Test-Path -LiteralPath $ResolvedDist -PathType Container)) {
    throw "PrebuiltDistDir not found: $PrebuiltDistDir"
  }
  Write-Host "1/4 client and desktop app (prebuilt from $ResolvedDist)"
  $SrcDesktop = Join-Path $ResolvedDist "simmy-desktop.exe"
  if (-not (Test-Path -LiteralPath $SrcDesktop -PathType Leaf)) {
    $SrcDesktop = Join-Path $ResolvedDist "openskydive-desktop.exe"
  }
  if (-not (Test-Path -LiteralPath $SrcDesktop -PathType Leaf)) {
    throw "neither simmy-desktop.exe nor openskydive-desktop.exe found in $ResolvedDist"
  }
  $SrcWindows = Join-Path $ResolvedDist "openskydive-windows.exe"
  if (-not (Test-Path -LiteralPath $SrcWindows -PathType Leaf)) {
    throw "openskydive-windows.exe not found in $ResolvedDist"
  }
  Copy-Item -LiteralPath $SrcDesktop -Destination (Join-Path $Stage "bin\simmy-desktop.exe")
  Copy-Item -LiteralPath $SrcWindows -Destination (Join-Path $Stage "bin\openskydive-windows.exe")
} else {
  Write-Host "1/4 client and desktop app (release)"
  # No build-machine paths in the binary: panic locations name the checkout
  # and the cargo registry (which holds the user name); map both to neutral names.
  # Also keep OPT_LEVEL=s, LTO=false, STRIP=debuginfo so Windows 11 Smart App
  # Control does not block unsigned stripped LTO GUI executables.
  $PrevRustFlags = [Environment]::GetEnvironmentVariable("RUSTFLAGS", "Process")
  $PrevOptLevel = [Environment]::GetEnvironmentVariable("CARGO_PROFILE_RELEASE_OPT_LEVEL", "Process")
  $PrevLto = [Environment]::GetEnvironmentVariable("CARGO_PROFILE_RELEASE_LTO", "Process")
  $PrevStrip = [Environment]::GetEnvironmentVariable("CARGO_PROFILE_RELEASE_STRIP", "Process")
  try {
    $env:RUSTFLAGS = "--remap-path-prefix=$Root=openskydive --remap-path-prefix=$CargoHome=cargo"
    $env:CARGO_PROFILE_RELEASE_OPT_LEVEL = "s"
    $env:CARGO_PROFILE_RELEASE_LTO = "false"
    $env:CARGO_PROFILE_RELEASE_STRIP = "false"
    cargo build --locked --release --manifest-path (Join-Path $Root "clients\Cargo.toml") -p openskydive-windows --bin openskydive-windows -p openskydive-desktop --bin openskydive-desktop
    if ($LASTEXITCODE -ne 0) { throw "cargo build failed" }
  } finally {
    if ($null -eq $PrevRustFlags) { Remove-Item Env:RUSTFLAGS -ErrorAction SilentlyContinue } else { $env:RUSTFLAGS = $PrevRustFlags }
    if ($null -eq $PrevOptLevel) { Remove-Item Env:CARGO_PROFILE_RELEASE_OPT_LEVEL -ErrorAction SilentlyContinue } else { $env:CARGO_PROFILE_RELEASE_OPT_LEVEL = $PrevOptLevel }
    if ($null -eq $PrevLto) { Remove-Item Env:CARGO_PROFILE_RELEASE_LTO -ErrorAction SilentlyContinue } else { $env:CARGO_PROFILE_RELEASE_LTO = $PrevLto }
    if ($null -eq $PrevStrip) { Remove-Item Env:CARGO_PROFILE_RELEASE_STRIP -ErrorAction SilentlyContinue } else { $env:CARGO_PROFILE_RELEASE_STRIP = $PrevStrip }
  }
  Copy-Item (Join-Path $Root "clients\target\release\openskydive-windows.exe") (Join-Path $Stage "bin\openskydive-windows.exe")
  Copy-Item (Join-Path $Root "clients\target\release\openskydive-desktop.exe") (Join-Path $Stage "bin\simmy-desktop.exe")
}

$SrcIcon = Join-Path $Root "assets\simmy.ico"
if (-not (Test-Path -LiteralPath $SrcIcon -PathType Leaf)) {
  throw "required application icon is missing: $SrcIcon"
}
$StagedIcon = Join-Path $Stage "simmy.ico"
Copy-Item -LiteralPath $SrcIcon -Destination $StagedIcon
if ((Get-Item -LiteralPath $StagedIcon).Length -eq 0) {
  throw "staged application icon is empty: $StagedIcon"
}

$DesktopExe = Join-Path $Stage "bin\simmy-desktop.exe"
$WindowsExe = Join-Path $Stage "bin\openskydive-windows.exe"
foreach ($RequiredExe in @($DesktopExe, $WindowsExe)) {
  if (-not (Test-Path -LiteralPath $RequiredExe -PathType Leaf)) {
    throw "required Windows application is missing from MSI staging: $RequiredExe"
  }
  if ((Get-Item -LiteralPath $RequiredExe).Length -eq 0) {
    throw "required Windows application is empty in MSI staging: $RequiredExe"
  }
}
$Wxs = Get-Content (Join-Path $Here "OpenSkydive.wxs") -Raw
if ($Wxs -notmatch 'Scope="perUser"') {
  throw 'OpenSkydive.wxs must specify Scope="perUser" for zero-elevation installation into %LocalAppData%\Programs\Simmy'
}
if ($Wxs -notmatch '<Shortcut\b[^>]*Name="Simmy"[^>]*Target="\[INSTALLFOLDER\]brain\\python\\pythonw\.exe"') {
  throw "MSI Start Menu shortcut must be named Simmy and target PSF-signed [INSTALLFOLDER]brain\python\pythonw.exe"
}

Write-Host "2/4 standalone Python 3.11+, checked"
$IsEmbedZip = $PythonUrl.ToLowerInvariant().EndsWith(".zip")
$Archive = Join-Path $Out ($(if ($IsEmbedZip) { "python-embed.zip" } else { "python.tar.gz" }))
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
$Actual = (Get-FileHash -Algorithm SHA256 $Archive).Hash
if ($Actual -ne $ExpectedSha) { throw "Python archive SHA-256 is $Actual, expected $PythonSha256" }
$PyDir = Join-Path $Stage "brain\python"
if ($IsEmbedZip) {
  New-Item -ItemType Directory -Force -Path $PyDir | Out-Null
  Expand-Archive -Path $Archive -DestinationPath $PyDir -Force
  # Enable Lib\site-packages in python3XX._pth so -I finds bundled packages cleanly.
  $PthFile = Get-ChildItem -Path $PyDir -Filter "python*._pth" -File | Select-Object -First 1
  if (-not $PthFile) { throw "embeddable Python zip missing python*._pth file" }
  $PthLines = @(Get-Content -LiteralPath $PthFile.FullName | Where-Object { $_ -notmatch '^\s*#\s*import site' -and $_ -notmatch '^\s*Lib\\site-packages\s*$' })
  $PthLines += "Lib\site-packages"
  $PthLines += "import site"
  Set-Content -LiteralPath $PthFile.FullName -Value $PthLines -Encoding ASCII
  New-Item -ItemType Directory -Force -Path (Join-Path $PyDir "Lib\site-packages") | Out-Null
} else {
  tar -xzf $Archive -C (Join-Path $Stage "brain")
  if ($LASTEXITCODE -ne 0) { throw "cannot extract the Python archive" }
}
$Python = Join-Path $PyDir "python.exe"
if (-not (Test-Path $Python)) { throw "the archive has no python.exe" }
& $Python -I -c "import sys; sys.exit(0 if sys.version_info[:2] >= (3, 11) else 1)"
if ($LASTEXITCODE -ne 0) { throw "Simmy requires Python 3.11 or newer" }

Write-Host "3/4 core brain and its pinned dependencies only (wheels only, zero local AI runtimes)"
$ReqFile = Join-Path $Out "core-requirements.txt"
$WheelDir = Join-Path $Out "wheel"
if (Test-Path $WheelDir) { Remove-Item -Recurse -Force $WheelDir }
New-Item -ItemType Directory -Force -Path $WheelDir | Out-Null

# Extract pinned [project].dependencies from pyproject.toml and install strictly
# from binary wheels (never [local-stt] or [voice-windows]).
$ExtractDepsPy = "import pathlib, sys, tomllib; deps = tomllib.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))['project']['dependencies']; assert deps; pathlib.Path(sys.argv[2]).write_text('\n'.join(deps) + '\n', encoding='utf-8')"
& $Python -I -B -c $ExtractDepsPy (Join-Path $Root "pyproject.toml") $ReqFile
if ($LASTEXITCODE -ne 0) { throw "failed to extract pinned core dependencies from pyproject.toml" }

if ($IsEmbedZip) {
  $SitePackages = Join-Path $PyDir "Lib\site-packages"
  $PyVer = (& $Python -I -B -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')").Trim()
  $UvCmd = Get-Command -Name "uv" -ErrorAction SilentlyContinue
  if ($UvCmd) {
    & $UvCmd.Source pip install --target $SitePackages --python-version $PyVer --only-binary :all: -r $ReqFile
    if ($LASTEXITCODE -ne 0) { throw "uv pip install of core brain dependencies failed" }
  } else {
    $HostPy = Get-Command -Name "python" -ErrorAction SilentlyContinue
    if (-not $HostPy) { throw "Embeddable Python MSI build requires uv or host python with pip" }
    & $HostPy.Source -m pip install --disable-pip-version-check --no-cache-dir --no-compile --only-binary=:all: --python-version $PyVer --target $SitePackages -r $ReqFile
    if ($LASTEXITCODE -ne 0) { throw "pip install of core brain dependencies failed" }
  }
  # Stage pure-Python openskydive package + minimal dist-info directly (avoids
  # spawning temp venv build-isolation shims that Smart App Control can block).
  Copy-Item -Recurse -Force (Join-Path $Root "src\openskydive") (Join-Path $SitePackages "openskydive")
  $DistInfo = Join-Path $SitePackages "openskydive-$Version.dist-info"
  New-Item -ItemType Directory -Force -Path $DistInfo | Out-Null
  Set-Content -LiteralPath (Join-Path $DistInfo "METADATA") -Encoding UTF8 -Value @(
    "Metadata-Version: 2.1",
    "Name: openskydive",
    "Version: $Version",
    "Summary: Simmy - open-source Gemini-only Windows desktop AI assistant built on OpenSkydive"
  )
  Set-Content -LiteralPath (Join-Path $DistInfo "INSTALLER") -Encoding ASCII -Value "simmy-msi"
  $BinInSite = Join-Path $SitePackages "bin"
  if (Test-Path $BinInSite) { Remove-Item -Recurse -Force $BinInSite }
} else {
  & $Python -I -m pip install --disable-pip-version-check --no-cache-dir --no-compile --no-warn-script-location --only-binary=:all: -r $ReqFile
  if ($LASTEXITCODE -ne 0) { throw "pip install of core brain dependencies failed" }

  & $Python -I -m pip wheel --disable-pip-version-check --no-cache-dir --no-deps --only-binary=:all: -w $WheelDir "${Root}"
  if ($LASTEXITCODE -ne 0) { throw "pip wheel of openskydive failed" }
  $BuiltWheels = @(Get-ChildItem -Path $WheelDir -Filter "openskydive-*.whl" -File)
  if ($BuiltWheels.Count -ne 1) { throw "expected exactly one openskydive wheel in $WheelDir, found $($BuiltWheels.Count)" }
  & $Python -I -m pip install --disable-pip-version-check --no-cache-dir --no-compile --no-warn-script-location --no-deps --only-binary=:all: $BuiltWheels[0].FullName
  if ($LASTEXITCODE -ne 0) { throw "pip install of built openskydive wheel failed" }
}

# Strip this machine's paths, as the macOS DMG build does:
# - direct_url.json records the checkout or wheel path this was installed from (file:///...);
# - console-script launchers in Scripts\ embed the build-time python.exe path
#   (the brain runs as `python.exe -I -B -m openskydive.cli`);
# - byte-code is compiled once here with the stage folder stripped (-s) and a
#   neutral prefix (-p), and unchecked-hash so it stays valid wherever it lands.
#   -B stops this very run writing byte-code that still names the stage folder
#   for the modules it imports, and -f rewrites any that already exist.
Get-ChildItem -Path (Join-Path $PyDir "Lib\site-packages") -Recurse -Filter "direct_url.json" | Remove-Item -Force
$Scripts = Join-Path $PyDir "Scripts"
if (Test-Path $Scripts) { Remove-Item -Recurse -Force $Scripts }
Get-ChildItem -Path $PyDir -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force
& $Python -I -B -m compileall -q -f -j 0 --invalidation-mode unchecked-hash -s $PyDir -p "brain\python" (Join-Path $PyDir "Lib")
if ($LASTEXITCODE -ne 0) { throw "compileall failed" }
& $Python -I -B -c "import openskydive, sys; print('brain', openskydive.__name__, sys.version)"
if ($LASTEXITCODE -ne 0) { throw "the bundled brain does not import" }
& $Python -I -B -c "import importlib.util, sys; bad = [m for m in ('onnxruntime', 'onnx_asr', 'faster_whisper', 'ctranslate2', 'numpy', 'torch') if importlib.util.find_spec(m) is not None]; print('forbidden:', bad) if bad else None; sys.exit(1 if bad else 0)"
if ($LASTEXITCODE -ne 0) { throw "forbidden local AI runtime packages were bundled into the MSI" }

Copy-Item (Join-Path $Here "openskydive-brain.cmd") $Stage
Copy-Item (Join-Path $Here "simmy.cmd") (Join-Path $Stage "bin")
Copy-Item (Join-Path $Here "openskydive-speech-model.cmd") (Join-Path $Stage "bin")
Copy-Item (Join-Path $Here "openskydive-run.cmd") (Join-Path $Stage "bin")
Copy-Item (Join-Path $Root "LICENSE") (Join-Path $Stage "LICENSE.txt")

$SimmyLauncher = Join-Path $Stage "bin\simmy.cmd"
if (-not (Test-Path -LiteralPath $SimmyLauncher -PathType Leaf) -or (Get-Item -LiteralPath $SimmyLauncher).Length -eq 0) {
  throw "required Simmy launcher is missing from MSI staging: $SimmyLauncher"
}

# Nothing in the package may name the checkout, the stage folder or the cargo
# home (the build user's profile): fail the build if any file does.
$Needles = @($Root, $Stage, $CargoHome) | ForEach-Object { $_; $_.Replace('\', '/') } | Select-Object -Unique
# Third-party wheels are not ours to check: upstream builds embed their own CI
# paths (a Rust crate's cargo path, which on a runner is this user's cargo home).
# OpenSkydive's own package and metadata inside site-packages are still checked.
$Site = (Join-Path $PyDir "Lib\site-packages") + "\"
$Ours = Get-ChildItem -Path $Stage -Recurse -File | Where-Object {
  -not $_.FullName.StartsWith($Site, [System.StringComparison]::OrdinalIgnoreCase) -or
  $_.FullName.Substring($Site.Length) -match '^openskydive([\\/]|-)'
}
$Hits = $Ours | Select-String -SimpleMatch -Pattern $Needles -List
if ($Hits) {
  $Hits | ForEach-Object { Write-Host "build path in: $($_.Path)" }
  throw "build-machine paths left in the package (see above)"
}

Write-Host "4/4 MSI (WiX $WixVersion)"
$Tools = Join-Path $Out "tools"
New-Item -ItemType Directory -Force -Path $Tools | Out-Null
$WixExe = Join-Path $Tools "wix.exe"
$WixDir = Join-Path $Tools "wix-$WixVersion"
$Msi = Join-Path $Out "Simmy-$Version-x64.msi"
$WixBuildArgs = @(
  "build",
  (Join-Path $Here "OpenSkydive.wxs"),
  "-arch", "x64",
  "-d", "Version=$Version",
  "-d", "StageDir=$Stage",
  "-o", $Msi
)

function Find-ExtractedWixDll {
  param([Parameter(Mandatory = $true)] [string] $BaseDir)
  foreach ($Rel in @("tools\net8.0\any\wix.dll", "tools\net6.0\any\wix.dll")) {
    $Candidate = Join-Path $BaseDir $Rel
    if (Test-Path -LiteralPath $Candidate -PathType Leaf) {
      return $Candidate
    }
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
    throw "dotnet (either .NET SDK or .NET 6+/8+/10+ Runtime) is required to run WiX $WixVersion"
  }
  $SdkLines = @(& dotnet --list-sdks 2>$null | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
  if ($LASTEXITCODE -eq 0 -and $SdkLines.Count -gt 0) {
    Write-Host "  Installing WiX $WixVersion via dotnet tool install (.NET SDK detected)"
    & dotnet tool install --tool-path $Tools wix --version $WixVersion
    if ($LASTEXITCODE -ne 0) { throw "cannot install WiX $WixVersion" }
    $WixRunnerExe = $WixExe
  } else {
    Write-Host "  No .NET SDK detected; downloading pinned wix.$WixVersion.nupkg directly from NuGet"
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
    if (-not $WixDll) {
      throw "extracted wix.$WixVersion.nupkg is missing wix.dll under $WixDir\tools"
    }
  }
}

if ($WixRunnerExe) {
  & $WixRunnerExe @WixBuildArgs
} else {
  & dotnet --roll-forward Major $WixDll @WixBuildArgs
}
if ($LASTEXITCODE -ne 0) { throw "wix build failed" }

$Hash = (Get-FileHash -Algorithm SHA256 $Msi).Hash
Write-Host "built $Msi"
Write-Host "sha256 $Hash"
Write-Host "Not signed and not published. Per-user install (no UAC admin required): msiexec /i `"$Msi`""
