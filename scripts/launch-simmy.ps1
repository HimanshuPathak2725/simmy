<#
.SYNOPSIS
  Launch Simmy cleanly via signed pythonw.exe (-m openskydive.win_host) with
  GEMINI_API_KEY loaded from the Windows User/Machine environment if absent.

.DESCRIPTION
  1. Loads GEMINI_API_KEY (or GOOGLE_API_KEY fallback) from Windows User or
     Machine environment variables when not already set in the current process.
     Never prints or logs the key value.
  2. Finds a 100% signed Python interpreter (repo .venv\Scripts\pythonw.exe or
     the bundled MSI brain\python\pythonw.exe) so Windows 11 Smart App Control
     never blocks startup.
  3. Launches openskydive.win_host, which embeds the local Gemini-only brain on
     127.0.0.1 and opens the Liquid-Glass floating UI inside signed Microsoft
     Edge / Google Chrome app mode.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1 -Onboarding

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1 -OpenPanel settings -Wait
#>
param(
  [switch] $StartBrain,
  [switch] $Wait,
  [switch] $Minimized,
  [switch] $Onboarding,
  [ValidateSet("", "onboarding", "settings", "palette", "chat")]
  [string] $OpenPanel = "",
  [int] $Port = 8765
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$SrcDir = Join-Path $RepoRoot "src"

function Import-EnvVarFromWindows {
  param([Parameter(Mandatory = $true)] [string] $Name)
  $Current = [Environment]::GetEnvironmentVariable($Name, "Process")
  if (-not [string]::IsNullOrWhiteSpace($Current)) {
    return "Process"
  }
  foreach ($Scope in @("User", "Machine")) {
    $Value = [Environment]::GetEnvironmentVariable($Name, $Scope)
    if (-not [string]::IsNullOrWhiteSpace($Value)) {
      # Inherited by child processes via environment block; never printed or passed on CLI.
      [Environment]::SetEnvironmentVariable($Name, $Value, "Process")
      return $Scope
    }
  }
  return $null
}

$GeminiScope = Import-EnvVarFromWindows -Name "GEMINI_API_KEY"
if ($GeminiScope) {
  Write-Host "GEMINI_API_KEY: available ($GeminiScope environment; value hidden)."
} else {
  $GoogleScope = Import-EnvVarFromWindows -Name "GOOGLE_API_KEY"
  if ($GoogleScope) {
    Write-Host "GOOGLE_API_KEY: available ($GoogleScope environment; value hidden)."
  } else {
    Write-Warning "GEMINI_API_KEY is not set. Gemini tasks will not run until you set a Google AI Studio Free Tier key:"
    Write-Host '  [Environment]::SetEnvironmentVariable("GEMINI_API_KEY", "<your-key>", "User")'
  }
}

$VenvPythonW = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$InstalledPythonW = if ($env:LOCALAPPDATA) {
  Join-Path $env:LOCALAPPDATA "Programs\Simmy\brain\python\pythonw.exe"
} else {
  ""
}

$PythonExe = $null
$UseIsolated = $false
if (Test-Path -LiteralPath $VenvPythonW -PathType Leaf) {
  $PythonExe = $VenvPythonW
} elseif ($InstalledPythonW -and (Test-Path -LiteralPath $InstalledPythonW -PathType Leaf)) {
  $PythonExe = $InstalledPythonW
  $UseIsolated = $true
} elseif (Test-Path -LiteralPath $VenvPython -PathType Leaf) {
  $PythonExe = $VenvPython
} else {
  $OnPath = Get-Command -Name "pythonw.exe" -ErrorAction SilentlyContinue
  if ($OnPath) {
    $PythonExe = $OnPath.Source
  }
}

if (-not $PythonExe) {
  throw (
    "Signed Python interpreter not found (checked .venv\Scripts\pythonw.exe and " +
    "%LocalAppData%\Programs\Simmy\brain\python\pythonw.exe). Run .\scripts\setup-simmy-windows.ps1 first."
  )
}

if (-not $UseIsolated -and (Test-Path -LiteralPath $SrcDir -PathType Container)) {
  $ExistingPyPath = [Environment]::GetEnvironmentVariable("PYTHONPATH", "Process")
  if ([string]::IsNullOrWhiteSpace($ExistingPyPath)) {
    [Environment]::SetEnvironmentVariable("PYTHONPATH", $SrcDir, "Process")
  } else {
    [Environment]::SetEnvironmentVariable("PYTHONPATH", "$SrcDir;$ExistingPyPath", "Process")
  }
}

$HostArgs = @()
if ($UseIsolated) {
  $HostArgs += "-I"
}
$HostArgs += @("-B", "-m", "openskydive.win_host", "--port", "$Port")
if ($Minimized) {
  $HostArgs += "--minimized"
}
if ($Onboarding) {
  $HostArgs += "--onboarding"
}
if (-not [string]::IsNullOrWhiteSpace($OpenPanel)) {
  $HostArgs += @("--open-panel", $OpenPanel)
}

# Note: -StartBrain is accepted for compatibility; win_host embeds the local
# Gemini-only brain in-process on 127.0.0.1:$Port automatically.
$null = $StartBrain

Write-Host "Launching Simmy via signed $(Split-Path -Leaf $PythonExe) (127.0.0.1:$Port)..."
$Proc = Start-Process -FilePath $PythonExe -ArgumentList $HostArgs -WorkingDirectory $RepoRoot -PassThru
if ($Wait) {
  Wait-Process -Id $Proc.Id
}
