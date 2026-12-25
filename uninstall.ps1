# Simmy One-Command Windows Uninstaller (Zero Admin / Zero UAC)
#
# Run in PowerShell:
#   irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/uninstall.ps1 | iex
#
# Optional:
#   $env:SIMMY_PURGE_DATA = "1"   # Also delete user data (%APPDATA%\Simmy, %LOCALAPPDATA%\Simmy, %USERPROFILE%\.simmy) and stored API key credential

function Uninstall-Simmy {
  $ErrorActionPreference = "Stop"
  Set-StrictMode -Version Latest

  if ($env:OS -ne "Windows_NT") {
    throw "This uninstaller runs on Windows PowerShell."
  }

  Write-Host ""
  Write-Host "  Uninstalling Simmy..." -ForegroundColor White

  # 1. Remove per-user MSI installation if present in HKCU Uninstall registry
  $UninstallKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*"
  $MsiEntries = @(Get-ItemProperty -Path $UninstallKey -ErrorAction SilentlyContinue | Where-Object {
    ($_.PSObject.Properties["DisplayName"] -and $_.DisplayName -eq "Simmy") -and
    ($_.PSObject.Properties["UninstallString"] -and $_.UninstallString -match '\{[0-9A-Fa-f-]{36}\}')
  })
  foreach ($Entry in $MsiEntries) {
    if ($Entry.UninstallString -match '(\{[0-9A-Fa-f-]{36}\})') {
      $ProductCode = $Matches[1]
      Write-Host "  Removing MSI package ($ProductCode)..."
      $Proc = Start-Process -FilePath "msiexec.exe" -ArgumentList @("/x", $ProductCode, "/qn", "/norestart") -Wait -PassThru
      if ($Proc.ExitCode -ne 0 -and $Proc.ExitCode -ne 1605 -and $Proc.ExitCode -ne 3010) {
        Write-Warning "msiexec uninstall returned exit code $($Proc.ExitCode)."
      }
    }
  }

  # 2. Clean up portable install folder, Start Menu shortcut, login autostart, and PATH
  $InstallDir = if ($env:SIMMY_INSTALL_DIR) { $env:SIMMY_INSTALL_DIR.Trim() } else { Join-Path $env:LOCALAPPDATA "Programs\Simmy" }
  if (Test-Path -LiteralPath $InstallDir) {
    Write-Host "  Removing $InstallDir..."
    Remove-Item -LiteralPath $InstallDir -Recurse -Force -ErrorAction SilentlyContinue
  }

  $StartMenuDir = Join-Path ([Environment]::GetFolderPath("Programs")) "Simmy"
  if (Test-Path -LiteralPath $StartMenuDir) {
    Remove-Item -LiteralPath $StartMenuDir -Recurse -Force -ErrorAction SilentlyContinue
  }

  $RunKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
  if (Get-ItemProperty -Path $RunKey -Name "Simmy" -ErrorAction SilentlyContinue) {
    Remove-ItemProperty -Path $RunKey -Name "Simmy" -ErrorAction SilentlyContinue
  }

  $BinDir = Join-Path $InstallDir "bin"
  $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
  if (-not [string]::IsNullOrWhiteSpace($UserPath)) {
    $Filtered = @($UserPath -split ";" | Where-Object {
      -not [string]::IsNullOrWhiteSpace($_) -and
      ($_.TrimEnd("\") -ine $BinDir.TrimEnd("\"))
    })
    [Environment]::SetEnvironmentVariable("Path", ($Filtered -join ";"), "User")
  }

  $DataDir = Join-Path $env:APPDATA "Simmy"
  $LocalDataDir = Join-Path $env:LOCALAPPDATA "Simmy"
  $LegacyDataDir = Join-Path $env:USERPROFILE ".simmy"
  if ($env:SIMMY_PURGE_DATA -eq "1") {
    foreach ($Dir in @($DataDir, $LocalDataDir, $LegacyDataDir)) {
      if (-not [string]::IsNullOrWhiteSpace($Dir) -and (Test-Path -LiteralPath $Dir)) {
        Write-Host "  Removing Simmy data ($Dir)..."
        Remove-Item -LiteralPath $Dir -Recurse -Force -ErrorAction SilentlyContinue
      }
    }
    if (Get-Command "cmdkey.exe" -ErrorAction SilentlyContinue) {
      Write-Host "  Removing stored Simmy:GEMINI_API_KEY credential..."
      $PrevEap = $ErrorActionPreference
      $ErrorActionPreference = "SilentlyContinue"
      try {
        & cmdkey.exe /delete:LegacyGeneric:target=Simmy:GEMINI_API_KEY 2>$null | Out-Null
        & cmdkey.exe /delete:Simmy:GEMINI_API_KEY 2>$null | Out-Null
      } finally {
        $ErrorActionPreference = $PrevEap
      }
    }
  } elseif ((Test-Path -LiteralPath $DataDir) -or (Test-Path -LiteralPath $LocalDataDir) -or (Test-Path -LiteralPath $LegacyDataDir)) {
    Write-Host "  Kept user settings & local data in $DataDir (set `$env:SIMMY_PURGE_DATA='1' to purge)." -ForegroundColor DarkGray
  }

  Write-Host "  Simmy has been uninstalled." -ForegroundColor Green
  Write-Host ""
}

Uninstall-Simmy
