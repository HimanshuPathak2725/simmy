<#
.SYNOPSIS
  Launch Simmy cleanly via signed pythonw.exe (-m simmy.win_host) in default
  zero-port native WebView2 mode, or optional loopback -Server / -EdgeFallback
  mode, with GEMINI_API_KEY checked across env vars and Windows Credential
  Manager.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1 -Onboarding

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1 -Server -Port 8765
#>
param(
  [Alias("StartBrain")]
  [switch] $Server,
  [switch] $EdgeFallback,
  [switch] $Wait,
  [switch] $Minimized,
  [switch] $Onboarding,
  [ValidateSet("", "dot", "compact", "onboarding", "settings", "palette", "chat")]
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
  if (-not [string]::IsNullOrWhiteSpace($Current)) { return "Process" }
  foreach ($Scope in @("User", "Machine")) {
    $Value = [Environment]::GetEnvironmentVariable($Name, $Scope)
    if (-not [string]::IsNullOrWhiteSpace($Value)) {
      [Environment]::SetEnvironmentVariable($Name, $Value, "Process")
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

$GeminiScope = Import-EnvVarFromWindows -Name "GEMINI_API_KEY"
if ($GeminiScope) {
  Write-Host "GEMINI_API_KEY: available ($GeminiScope environment; value hidden)."
} else {
  $GoogleScope = Import-EnvVarFromWindows -Name "GOOGLE_API_KEY"
  if ($GoogleScope) {
    Write-Host "GOOGLE_API_KEY: available ($GoogleScope environment; value hidden)."
  } elseif (Test-WindowsCredManKey -Target "Simmy:GEMINI_API_KEY") {
    Write-Host "GEMINI_API_KEY: stored in Windows Credential Manager (Simmy:GEMINI_API_KEY; value hidden)."
  } else {
    Write-Warning "GEMINI_API_KEY is not set in environment variables or Windows Credential Manager. Gemini tasks will not run until you add a Google AI Studio Free Tier key:"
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
  if ($OnPath) { $PythonExe = $OnPath.Source }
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

$UseLoopback = $Server -or $EdgeFallback
$HostArgs = @()
if ($UseIsolated) { $HostArgs += "-I" }
$HostArgs += @("-B", "-m", "simmy.win_host")
if ($Server) { $HostArgs += "--server" }
if ($EdgeFallback) { $HostArgs += "--edge-fallback" }
if ($UseLoopback) { $HostArgs += @("--port", "$Port") }
if ($Minimized) { $HostArgs += "--minimized" }
if ($Onboarding) { $HostArgs += "--onboarding" }
if (-not [string]::IsNullOrWhiteSpace($OpenPanel)) { $HostArgs += @("--open-panel", $OpenPanel) }

if ($UseLoopback) {
  Write-Host "Launching Simmy via signed $(Split-Path -Leaf $PythonExe) (127.0.0.1:$Port)..."
} else {
  Write-Host "Launching Simmy via signed $(Split-Path -Leaf $PythonExe) (zero-port native WebView2)..."
}

$Proc = Start-Process -FilePath $PythonExe -ArgumentList $HostArgs -WorkingDirectory $RepoRoot -PassThru
if ($Wait) {
  Wait-Process -Id $Proc.Id
}
