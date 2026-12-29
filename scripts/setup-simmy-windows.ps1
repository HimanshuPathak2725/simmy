<#
.SYNOPSIS
  Reproducible Windows setup for Simmy: Python 3.11+, .venv (zero local AI
  runtimes), Microsoft-signed WebView2Loader.dll staging, GEMINI_API_KEY check
  (env + Windows Credential Manager), doctor, and disk-usage report.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\setup-simmy-windows.ps1

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\setup-simmy-windows.ps1 -Dev
#>
param(
  [string] $Python = "",
  [switch] $Dev,
  [switch] $RecreateVenv
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

try {
  [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {
  # Managed automatically on modern .NET runtimes.
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvDir = Join-Path $RepoRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"

function Test-PythonCandidate {
  param(
    [Parameter(Mandatory = $true)] [string] $Command,
    [string[]] $PrefixArgs = @()
  )
  $CmdInfo = Get-Command -Name $Command -ErrorAction SilentlyContinue
  if (-not $CmdInfo) { return $null }
  $Probe = "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}'); print(sys.executable); sys.exit(0 if sys.version_info[:2] >= (3, 11) else 1)"
  $ArgList = @()
  if ($PrefixArgs.Count -gt 0) { $ArgList += $PrefixArgs }
  $ArgList += @("-c", $Probe)
  try {
    $Output = @(& $CmdInfo.Source @ArgList 2>$null)
    if ($LASTEXITCODE -eq 0 -and $Output.Count -ge 2) {
      $VersionText = $Output[0].ToString().Trim()
      $RealExe = $Output[1].ToString().Trim()
      if ($VersionText -match '^\d+\.\d+\.\d+$' -and (Test-Path -LiteralPath $RealExe -PathType Leaf)) {
        return [PSCustomObject]@{
          Command        = $Command
          RealExecutable = $RealExe
          Version        = $VersionText
        }
      }
    }
  } catch {
    return $null
  }
  return $null
}

function Find-Python311Plus {
  param([string] $Requested)
  if (-not [string]::IsNullOrWhiteSpace($Requested)) {
    $Found = Test-PythonCandidate -Command $Requested
    if (-not $Found) {
      throw "Requested Python '$Requested' was not found or is older than Python 3.11."
    }
    return $Found
  }
  $Candidates = @(
    @{ Command = "py"; PrefixArgs = @("-3.13") },
    @{ Command = "py"; PrefixArgs = @("-3.12") },
    @{ Command = "py"; PrefixArgs = @("-3.11") },
    @{ Command = "py"; PrefixArgs = @("-3") },
    @{ Command = "python"; PrefixArgs = @() },
    @{ Command = "python3"; PrefixArgs = @() }
  )
  foreach ($Candidate in $Candidates) {
    $Found = Test-PythonCandidate -Command $Candidate.Command -PrefixArgs $Candidate.PrefixArgs
    if ($Found) { return $Found }
  }
  return $null
}

function Resolve-SecretEnvPresence {
  param([Parameter(Mandatory = $true)] [string] $Name)
  $ProcVal = [Environment]::GetEnvironmentVariable($Name, "Process")
  if (-not [string]::IsNullOrWhiteSpace($ProcVal)) {
    return "Process"
  }
  foreach ($Scope in @("User", "Machine")) {
    $Val = [Environment]::GetEnvironmentVariable($Name, $Scope)
    if (-not [string]::IsNullOrWhiteSpace($Val)) {
      [Environment]::SetEnvironmentVariable($Name, $Val, "Process")
      return $Scope
    }
  }
  return $null
}

function Test-WindowsCredManKey {
  param([Parameter(Mandatory = $true)] [string] $Target)
  $CmdKey = Get-Command -Name "cmdkey" -ErrorAction SilentlyContinue
  if (-not $CmdKey) { return $false }
  $PrevEap = $ErrorActionPreference
  $ErrorActionPreference = "SilentlyContinue"
  try {
    $Output = (& cmdkey /list:$Target 2>&1) | Out-String
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($Output)) {
      return $false
    }
    return ($Output -match ("(?m)^\s+\S+.*" + [regex]::Escape($Target) + "\s*$"))
  } catch {
    return $false
  } finally {
    $ErrorActionPreference = $PrevEap
  }
}

function Install-DevWebView2Loader {
  param([Parameter(Mandatory = $true)] [string] $RootDir)

  $SpecPath = Join-Path $RootDir "packaging\windows\webview2-loader.json"
  if (-not (Test-Path -LiteralPath $SpecPath -PathType Leaf)) {
    throw "Missing WebView2 loader manifest: $SpecPath"
  }

  $Spec = Get-Content -LiteralPath $SpecPath -Raw | ConvertFrom-Json
  $Url = [string]$Spec.url
  $ExpectedNupkgSha = ([string]$Spec.nupkg_sha256).ToUpperInvariant()
  $DllEntry = [string]$Spec.dll_entry
  $ExpectedDllSha = ([string]$Spec.dll_sha256).ToUpperInvariant()

  if ([string]::IsNullOrWhiteSpace($Url) -or -not $Url.StartsWith("https://")) {
    throw "Invalid WebView2 NuGet URL in webview2-loader.json: $Url"
  }
  if ($ExpectedNupkgSha -notmatch '^[0-9A-F]{64}$') {
    throw "Invalid WebView2 nupkg_sha256 in webview2-loader.json: $ExpectedNupkgSha"
  }
  if ([string]::IsNullOrWhiteSpace($DllEntry)) {
    throw "Invalid WebView2 dll_entry in webview2-loader.json"
  }
  if ($ExpectedDllSha -notmatch '^[0-9A-F]{64}$') {
    throw "Invalid WebView2 dll_sha256 in webview2-loader.json: $ExpectedDllSha"
  }

  $WebView2Dir = [System.IO.Path]::GetFullPath((Join-Path $RootDir "brain\webview2"))
  $WebView2Dll = [System.IO.Path]::GetFullPath((Join-Path $WebView2Dir "WebView2Loader.dll"))

  if (Test-Path -LiteralPath $WebView2Dll -PathType Leaf) {
    $ExistingDllSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $WebView2Dll).Hash.ToUpperInvariant()
    if ($ExistingDllSha -eq $ExpectedDllSha) {
      Write-Host "  WebView2Loader.dll: already staged and SHA-256 verified ($WebView2Dll)"
      return
    }
    Write-Host "  Existing WebView2Loader.dll hash mismatch; refreshing from pinned Microsoft NuGet package..."
  }

  New-Item -ItemType Directory -Force -Path $WebView2Dir | Out-Null

  $CachedNupkg = [System.IO.Path]::GetFullPath((Join-Path $RootDir "packaging\windows\out\microsoft.web.webview2.nupkg"))
  $NupkgPath = $null
  $TmpDir = $null

  try {
    if ((Test-Path -LiteralPath $CachedNupkg -PathType Leaf) -and
        ((Get-FileHash -Algorithm SHA256 -LiteralPath $CachedNupkg).Hash.ToUpperInvariant() -eq $ExpectedNupkgSha)) {
      $NupkgPath = $CachedNupkg
      Write-Host "  Reusing verified cached WebView2 NuGet package ($NupkgPath)"
    } else {
      $TmpDir = [System.IO.Path]::GetFullPath((Join-Path ([System.IO.Path]::GetTempPath()) ("simmy-webview2-" + [Guid]::NewGuid().ToString("N"))))
      New-Item -ItemType Directory -Force -Path $TmpDir | Out-Null
      $NupkgPath = Join-Path $TmpDir "microsoft.web.webview2.nupkg"
      Write-Host "  Downloading pinned Microsoft.Web.WebView2 ($($Spec.version))..."
      $PrevProgress = $ProgressPreference
      $ProgressPreference = "SilentlyContinue"
      try {
        Invoke-WebRequest -Uri $Url -OutFile $NupkgPath -UseBasicParsing
      } finally {
        $ProgressPreference = $PrevProgress
      }
    }

    $ActualNupkgSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $NupkgPath).Hash.ToUpperInvariant()
    if ($ActualNupkgSha -ne $ExpectedNupkgSha) {
      throw "WebView2 NuGet package SHA-256 mismatch: got $ActualNupkgSha, expected $ExpectedNupkgSha"
    }

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $Zip = [System.IO.Compression.ZipFile]::OpenRead($NupkgPath)
    try {
      $Entry = $Zip.GetEntry($DllEntry)
      if ($null -eq $Entry) {
        $Entry = $Zip.Entries | Where-Object { $_.FullName -ieq $DllEntry } | Select-Object -First 1
      }
      if ($null -eq $Entry) {
        throw "WebView2 NuGet package missing required entry: $DllEntry"
      }
      [System.IO.Compression.ZipFileExtensions]::ExtractToFile($Entry, $WebView2Dll, $true)
    } finally {
      $Zip.Dispose()
    }

    if (-not (Test-Path -LiteralPath $WebView2Dll -PathType Leaf)) {
      throw "Failed to extract WebView2Loader.dll to $WebView2Dll"
    }
    $ActualDllSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $WebView2Dll).Hash.ToUpperInvariant()
    if ($ActualDllSha -ne $ExpectedDllSha) {
      Remove-Item -LiteralPath $WebView2Dll -Force -ErrorAction SilentlyContinue
      throw "WebView2Loader.dll SHA-256 mismatch: got $ActualDllSha, expected $ExpectedDllSha"
    }
    Write-Host "  Staged Microsoft-signed WebView2Loader.dll ($WebView2Dll; SHA-256 OK)"
  } finally {
    if ($TmpDir -and (Test-Path -LiteralPath $TmpDir)) {
      Remove-Item -LiteralPath $TmpDir -Recurse -Force -ErrorAction SilentlyContinue
    }
  }
}

function Get-FolderDiskUsage {
  param([Parameter(Mandatory = $true)] [string] $Path)
  if (-not (Test-Path -LiteralPath $Path -PathType Container)) { return $null }
  $Files = @(Get-ChildItem -LiteralPath $Path -Recurse -File -Force -ErrorAction SilentlyContinue)
  $TotalBytes = [int64]0
  foreach ($File in $Files) { $TotalBytes += $File.Length }
  return [PSCustomObject]@{
    Files  = $Files.Count
    Bytes  = $TotalBytes
    SizeMB = [math]::Round($TotalBytes / 1MB, 2)
  }
}

Write-Host "Simmy Windows Setup (strictly Gemini Free Tier / INR 0, zero local AI runtimes)"
Write-Host ""

Write-Host "1/6 Checking Python 3.11+ / uv"
$UvCmd = Get-Command -Name "uv" -ErrorAction SilentlyContinue
$PyInfo = Find-Python311Plus -Requested $Python
if ($UvCmd) {
  Write-Host "  uv: found ($($UvCmd.Source))"
} else {
  Write-Host "  uv: not installed (will use standard Python venv + pip)"
}
if ($PyInfo) {
  Write-Host "  Python: $($PyInfo.Version) ($($PyInfo.RealExecutable))"
} elseif (-not $UvCmd) {
  throw "Python 3.11 or newer (or uv) is required. Install Python 3.11+ from https://www.python.org/downloads/ or install uv."
} else {
  Write-Host "  System Python 3.11+ not on PATH; letting uv resolve Python >= 3.11."
}

Write-Host "2/6 Preparing .venv"
if ($RecreateVenv -and (Test-Path -LiteralPath $VenvDir)) {
  Write-Host "  Removing existing .venv (-RecreateVenv)"
  Remove-Item -LiteralPath $VenvDir -Recurse -Force
}
if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
  if ($UvCmd) {
    if ($PyInfo) {
      & $UvCmd.Source venv --python $PyInfo.RealExecutable $VenvDir
    } else {
      & $UvCmd.Source venv --python ">=3.11" $VenvDir
    }
    if ($LASTEXITCODE -ne 0) { throw "uv venv failed" }
  } else {
    & $PyInfo.RealExecutable -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "python -m venv failed" }
  }
} else {
  Write-Host "  Reusing existing .venv (pass -RecreateVenv to rebuild cleanly)"
}

$VenvVer = (& $VenvPython -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}'); sys.exit(0 if sys.version_info[:2] >= (3, 11) else 1)")
if ($LASTEXITCODE -ne 0) {
  throw ".venv Python must be 3.11 or newer. Re-run with -RecreateVenv."
}
Write-Host "  .venv Python: $($VenvVer.ToString().Trim())"

$InstallSpec = if ($Dev) { ".[dev,server,mcp]" } else { "." }
if ($Dev) {
  Write-Host '3/6 Installing Simmy + contributor extras (-e ".[dev,server,mcp]", zero local AI runtimes)'
} else {
  Write-Host "3/6 Installing minimal core dependencies only (-e ., pass -Dev for dev/server/mcp extras)"
}
Push-Location $RepoRoot
try {
  if ($UvCmd) {
    & $UvCmd.Source pip install --python $VenvPython -e $InstallSpec
    if ($LASTEXITCODE -ne 0) { throw "uv pip install -e $InstallSpec failed" }
  } else {
    & $VenvPython -m pip install --disable-pip-version-check -e $InstallSpec
    if ($LASTEXITCODE -ne 0) { throw "pip install -e $InstallSpec failed" }
  }
} finally {
  Pop-Location
}

$BadLocalRaw = & $VenvPython -c "import importlib.util; bad = [m for m in ('onnxruntime', 'onnx_asr', 'faster_whisper', 'ctranslate2', 'numpy', 'torch') if importlib.util.find_spec(m) is not None]; print(','.join(bad))"
$BadLocal = if ($null -ne $BadLocalRaw) { $BadLocalRaw.ToString().Trim() } else { "" }
if (-not [string]::IsNullOrWhiteSpace($BadLocal)) {
  Write-Warning "Existing .venv contains optional local AI packages ($BadLocal). Run .\scripts\setup-simmy-windows.ps1 -RecreateVenv for a minimal footprint."
} else {
  Write-Host "  Verified: zero local AI runtime packages installed in .venv."
}

Write-Host "4/6 Staging Microsoft-signed WebView2Loader.dll for native Liquid Glass UI"
Install-DevWebView2Loader -RootDir $RepoRoot

Write-Host "5/6 Checking GEMINI_API_KEY (value is never printed)"
$GeminiScope = Resolve-SecretEnvPresence -Name "GEMINI_API_KEY"
if ($GeminiScope) {
  Write-Host "  GEMINI_API_KEY: present ($GeminiScope environment; value hidden)"
} else {
  $GoogleScope = Resolve-SecretEnvPresence -Name "GOOGLE_API_KEY"
  if ($GoogleScope) {
    Write-Host "  GOOGLE_API_KEY: present ($GoogleScope environment; value hidden; GEMINI_API_KEY is recommended)"
  } elseif (Test-WindowsCredManKey -Target "Simmy:GEMINI_API_KEY") {
    Write-Host "  GEMINI_API_KEY: stored in Windows Credential Manager (Simmy:GEMINI_API_KEY; value hidden)"
  } else {
    Write-Warning "GEMINI_API_KEY is not set in environment variables or Windows Credential Manager."
    Write-Host "  Get a free Google AI Studio key (strictly INR 0, no billing required) and save it via Simmy onboarding or:"
    Write-Host '    [Environment]::SetEnvironmentVariable("GEMINI_API_KEY", "<your-key>", "User")'
  }
}

Write-Host "6/6 Running Simmy doctor"
Push-Location $RepoRoot
try {
  & $VenvPython -B -m simmy.cli doctor
  if ($LASTEXITCODE -ne 0) {
    throw "simmy doctor exited with code $LASTEXITCODE"
  }
} finally {
  Pop-Location
}

Write-Host ""
Write-Host "Disk usage summary:"
$VenvUsage = Get-FolderDiskUsage -Path $VenvDir
if ($VenvUsage) {
  Write-Host ("  .venv\ : {0:N2} MB ({1} files)" -f $VenvUsage.SizeMB, $VenvUsage.Files)
}
Write-Host ""
Write-Host "Ready! Launch Simmy with:"
Write-Host "  powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1"
