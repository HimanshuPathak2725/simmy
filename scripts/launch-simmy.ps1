<#
.SYNOPSIS
  Launch the Simmy Windows desktop app cleanly with GEMINI_API_KEY loaded from
  the Windows User/Machine environment if absent in the current shell.

.DESCRIPTION
  1. Loads GEMINI_API_KEY (or GOOGLE_API_KEY fallback) from Windows User or
     Machine environment variables when not already set in the current process.
     Never prints or logs the key value.
  2. Verifies dist\simmy-desktop.exe (or dist\openskydive-desktop.exe) exists.
  3. Launches the Simmy desktop window cleanly. Pass -StartBrain to also manage
     a local Gemini-only loopback brain from .venv when port 127.0.0.1:8765 is
     not already listening, and shut it down when the desktop window closes.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1 -StartBrain
#>
param(
  [switch] $StartBrain,
  [switch] $Wait
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$DistDir = Join-Path $RepoRoot "dist"
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"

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

function Test-LoopbackPort {
  param(
    [string] $HostAddress = "127.0.0.1",
    [int] $Port = 8765,
    [int] $TimeoutMs = 150
  )
  $Client = New-Object System.Net.Sockets.TcpClient
  try {
    $Async = $Client.BeginConnect($HostAddress, $Port, $null, $null)
    if ($Async.AsyncWaitHandle.WaitOne($TimeoutMs, $false)) {
      $Client.EndConnect($Async)
      return $true
    }
    return $false
  } catch {
    return $false
  } finally {
    $Client.Dispose()
  }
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

$Candidates = @(
  (Join-Path $DistDir "simmy-desktop.exe"),
  (Join-Path $DistDir "openskydive-desktop.exe")
)
$DesktopExe = $null
foreach ($Candidate in $Candidates) {
  if (Test-Path -LiteralPath $Candidate -PathType Leaf) {
    $DesktopExe = $Candidate
    break
  }
}
if (-not $DesktopExe) {
  throw (
    "Simmy desktop binary was not found in dist\ (checked dist\simmy-desktop.exe and dist\openskydive-desktop.exe).`n" +
    "Build the native Windows release binaries and stage them into dist\:`n" +
    "  cargo build --locked --release --manifest-path clients\Cargo.toml -p openskydive-windows --bin openskydive-windows -p openskydive-desktop --bin openskydive-desktop`n" +
    "  New-Item -ItemType Directory -Force dist | Out-Null`n" +
    "  Copy-Item clients\target\release\openskydive-desktop.exe dist\simmy-desktop.exe`n" +
    "  Copy-Item clients\target\release\openskydive-windows.exe dist\openskydive-windows.exe"
  )
}

$WindowsClientExe = Join-Path (Split-Path -Parent $DesktopExe) "openskydive-windows.exe"
if (-not (Test-Path -LiteralPath $WindowsClientExe -PathType Leaf)) {
  Write-Warning "Sibling binary openskydive-windows.exe was not found beside $(Split-Path -Leaf $DesktopExe); running tasks requires it."
}

$BrainProc = $null
if ($StartBrain -and -not (Test-LoopbackPort -Port 8765)) {
  if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
    throw ".venv\Scripts\python.exe was not found. Run .\scripts\setup-simmy-windows.ps1 first."
  }
  Write-Host "Starting local Gemini-only Simmy brain on ws://127.0.0.1:8765 ..."
  $BrainArgs = @(
    "-B", "-m", "openskydive.cli", "serve",
    "--host", "127.0.0.1",
    "--port", "8765",
    "--provider", "gemini:gemini-3.5-flash-lite",
    "--decider", "local",
    "--stt", "gemini:gemini-3.5-flash-lite"
  )
  $BrainProc = Start-Process -FilePath $VenvPython -ArgumentList $BrainArgs -WorkingDirectory $RepoRoot -WindowStyle Hidden -PassThru
  $Deadline = (Get-Date).AddSeconds(10)
  while (-not (Test-LoopbackPort -Port 8765)) {
    if ($BrainProc.HasExited) {
      throw "Local brain exited early with code $($BrainProc.ExitCode). Run .\.venv\Scripts\python.exe -B -m openskydive.cli serve to inspect output."
    }
    if ((Get-Date) -gt $Deadline) {
      try { Stop-Process -Id $BrainProc.Id -Force -ErrorAction SilentlyContinue } catch {}
      throw "Timed out waiting for local brain on 127.0.0.1:8765."
    }
    Start-Sleep -Milliseconds 150
  }
}

try {
  Write-Host "Launching Simmy ($(Split-Path -Leaf $DesktopExe))..."
  $DesktopProc = Start-Process -FilePath $DesktopExe -WorkingDirectory $RepoRoot -PassThru
  if ($BrainProc -or $Wait) {
    Wait-Process -Id $DesktopProc.Id
  } else {
    Start-Sleep -Milliseconds 1200
    if (-not (Test-LoopbackPort -Port 8765)) {
      Write-Host 'Tip: if the desktop window shows "Brain not connected", run .\.venv\Scripts\python.exe -B -m openskydive.cli serve (or re-launch with .\scripts\launch-simmy.ps1 -StartBrain).'
    }
  }
} finally {
  if ($BrainProc -and -not $BrainProc.HasExited) {
    Write-Host "Stopping local Simmy brain..."
    try { Stop-Process -Id $BrainProc.Id -Force -ErrorAction SilentlyContinue } catch {}
  }
}
