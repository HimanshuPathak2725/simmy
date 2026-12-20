<#
.SYNOPSIS
  Reproducible Windows setup for Simmy (built on OpenSkydive): Python 3.11+,
  minimal .venv (zero local AI runtimes), GEMINI_API_KEY check, doctor, and
  disk-usage report.

.DESCRIPTION
  1. Verifies Python 3.11+ (using uv if installed, or py / python).
  2. Creates .venv (or reuses an existing one unless -RecreateVenv is passed).
  3. Installs ONLY minimal core dependencies (-e .). Never installs [local-stt],
     [voice-windows], onnxruntime, onnx-asr, faster-whisper, or numpy.
  4. Checks whether GEMINI_API_KEY is present in Process, User, or Machine
     environment variables (never prints its value).
  5. Runs .venv\Scripts\simmy.exe doctor.
  6. Reports disk usage of .venv and dist\.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\setup-simmy-windows.ps1
#>
param(
  [string] $Python = "",
  [switch] $RecreateVenv
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvDir = Join-Path $RepoRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$SimmyExe = Join-Path $VenvDir "Scripts\simmy.exe"
$DistDir = Join-Path $RepoRoot "dist"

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
      # Load into current process only so simmy doctor can see it; never print value.
      [Environment]::SetEnvironmentVariable($Name, $Val, "Process")
      return $Scope
    }
  }
  return $null
}

function Get-FolderDiskUsage {
  param([Parameter(Mandatory = $true)] [string] $Path)
  if (-not (Test-Path -LiteralPath $Path -PathType Container)) {
    return $null
  }
  $Files = @(Get-ChildItem -LiteralPath $Path -Recurse -File -Force -ErrorAction SilentlyContinue)
  $TotalBytes = [int64]0
  foreach ($File in $Files) {
    $TotalBytes += $File.Length
  }
  return [PSCustomObject]@{
    Files   = $Files.Count
    Bytes   = $TotalBytes
    SizeMB  = [math]::Round($TotalBytes / 1MB, 2)
  }
}

Write-Host "Simmy Windows Setup (strictly Gemini Free Tier / INR 0, zero local AI runtimes)"
Write-Host ""

Write-Host "1/5 Checking Python 3.11+ / uv"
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

Write-Host "2/5 Preparing .venv"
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

Write-Host "3/5 Installing minimal core dependencies only (-e ., no [local-stt], no [voice-windows])"
if ($UvCmd) {
  & $UvCmd.Source pip install --python $VenvPython -e $RepoRoot
  if ($LASTEXITCODE -ne 0) { throw "uv pip install -e . failed" }
} else {
  & $VenvPython -m pip install --disable-pip-version-check -e $RepoRoot
  if ($LASTEXITCODE -ne 0) { throw "pip install -e . failed" }
}

$BadLocalRaw = & $VenvPython -c "import importlib.util; bad = [m for m in ('onnxruntime', 'onnx_asr', 'faster_whisper', 'ctranslate2', 'numpy', 'torch') if importlib.util.find_spec(m) is not None]; print(','.join(bad))"
$BadLocal = if ($null -ne $BadLocalRaw) { $BadLocalRaw.ToString().Trim() } else { "" }
if (-not [string]::IsNullOrWhiteSpace($BadLocal)) {
  Write-Warning "Existing .venv contains optional local AI packages ($BadLocal). Run .\scripts\setup-simmy-windows.ps1 -RecreateVenv for a minimal footprint."
} else {
  Write-Host "  Verified: zero local AI runtime packages installed in .venv."
}

Write-Host "4/5 Checking GEMINI_API_KEY (value is never printed)"
$GeminiScope = Resolve-SecretEnvPresence -Name "GEMINI_API_KEY"
if ($GeminiScope) {
  Write-Host "  GEMINI_API_KEY: present ($GeminiScope environment; value hidden)"
} else {
  $GoogleScope = Resolve-SecretEnvPresence -Name "GOOGLE_API_KEY"
  if ($GoogleScope) {
    Write-Host "  GOOGLE_API_KEY: present ($GoogleScope environment; value hidden; GEMINI_API_KEY is recommended)"
  } else {
    Write-Warning "GEMINI_API_KEY is not set in Process, User, or Machine environment."
    Write-Host "  Get a free Google AI Studio key (strictly INR 0, no billing required) and set it once:"
    Write-Host '    [Environment]::SetEnvironmentVariable("GEMINI_API_KEY", "<your-key>", "User")'
  }
}

Write-Host "5/5 Running Simmy doctor"
Push-Location $RepoRoot
try {
  # Run via signed python.exe -m openskydive.cli instead of .venv\Scripts\simmy.exe
  # so Windows 11 Smart App Control does not block unsigned console-script shims.
  & $VenvPython -B -m openskydive.cli doctor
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
} else {
  Write-Host "  .venv\ : not present"
}
$DistUsage = Get-FolderDiskUsage -Path $DistDir
if ($DistUsage) {
  Write-Host ("  dist\  : {0:N2} MB ({1} files)" -f $DistUsage.SizeMB, $DistUsage.Files)
} else {
  Write-Host "  dist\  : not created yet (build native Windows binaries into dist\ before running launch-simmy.ps1)"
}
