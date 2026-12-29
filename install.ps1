# Simmy One-Command Windows 11 Installer (Zero Admin / Zero UAC)
#
# Run in PowerShell (Windows PowerShell 5.1 or PowerShell 7):
#   irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex
#
# Or from Command Prompt (cmd.exe) / Win+R:
#   powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex"
#
# Optional environment overrides:
#   $env:SIMMY_VERSION        = "v0.3.3"    # Pin a specific release tag (default: latest)
#   $env:SIMMY_INSTALL_METHOD = "msi"       # "msi" (default, auto-falls back to zip) or "zip" (portable)
#   $env:SIMMY_INSTALL_DIR    = "..."       # Custom folder when SIMMY_INSTALL_METHOD="zip"
#   $env:SIMMY_NO_LAUNCH      = "1"         # Do not launch Simmy after installation
#   $env:SIMMY_RELEASE_URL    = "https://..." # Override release asset base URL (mirrors/tests)

function Install-Simmy {
  $ErrorActionPreference = "Stop"
  Set-StrictMode -Version Latest

  if ($env:OS -ne "Windows_NT") {
    throw "Simmy is a native Windows 10/11 (x64) desktop assistant. This installer runs on Windows PowerShell."
  }

  $Arch = [Environment]::GetEnvironmentVariable("PROCESSOR_ARCHITECTURE")
  $Wow64Arch = [Environment]::GetEnvironmentVariable("PROCESSOR_ARCHITEW6432")
  if ($Arch -ne "AMD64" -and $Wow64Arch -ne "AMD64") {
    throw "Simmy currently ships for Windows x64 (AMD64). Detected architecture: $Arch"
  }

  try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
  } catch {
    # Managed automatically on modern .NET / PowerShell 7+.
  }

  $Repo = "HimanshuPathak2725/simmy"
  $VersionTag = if ($env:SIMMY_VERSION) { $env:SIMMY_VERSION.Trim() } else { "" }
  $Method = if ($env:SIMMY_INSTALL_METHOD) { $env:SIMMY_INSTALL_METHOD.Trim().ToLowerInvariant() } else { "msi" }
  if ($Method -notin @("msi", "zip")) {
    throw "SIMMY_INSTALL_METHOD must be 'msi' or 'zip', got '$Method'."
  }

  if ($env:SIMMY_RELEASE_URL) {
    $BaseUrl = $env:SIMMY_RELEASE_URL.Trim().TrimEnd("/")
  } elseif ($VersionTag) {
    if (-not $VersionTag.StartsWith("v")) { $VersionTag = "v$VersionTag" }
    $BaseUrl = "https://github.com/$Repo/releases/download/$VersionTag"
  } else {
    $BaseUrl = "https://github.com/$Repo/releases/latest/download"
  }

  $SumsName = "SHA256SUMS.txt"

  function Get-ExpectedSha256 {
    param(
      [Parameter(Mandatory = $true)] [string] $ManifestPath,
      [Parameter(Mandatory = $true)] [string] $TargetName
    )
    foreach ($Line in (Get-Content -LiteralPath $ManifestPath)) {
      $Trimmed = $Line.Trim()
      if ([string]::IsNullOrWhiteSpace($Trimmed)) { continue }
      if ($Trimmed -match '^([0-9a-fA-F]{64})\s+\*?(.+)$') {
        $LineHash = $Matches[1].ToLowerInvariant()
        $LineName = $Matches[2].Trim()
        if ($LineName -eq $TargetName) {
          return $LineHash
        }
      }
    }
    return $null
  }

  function Get-VerifiedAsset {
    param(
      [Parameter(Mandatory = $true)] [string] $AssetName,
      [Parameter(Mandatory = $true)] [string] $DestPath,
      [Parameter(Mandatory = $true)] [string] $ManifestPath
    )
    $PrevProgress = $ProgressPreference
    $ProgressPreference = "SilentlyContinue"
    try {
      Write-Host "  Downloading $AssetName..."
      try {
        Invoke-WebRequest -Uri "$BaseUrl/$AssetName" -OutFile $DestPath -UseBasicParsing
      } catch {
        throw "Could not download $BaseUrl/$AssetName. Check https://github.com/$Repo/releases"
      }
    } finally {
      $ProgressPreference = $PrevProgress
    }

    try {
      Unblock-File -LiteralPath $DestPath -ErrorAction SilentlyContinue
    } catch {
      # Non-fatal if alternate data stream is absent.
    }

    $ExpectedHash = Get-ExpectedSha256 -ManifestPath $ManifestPath -TargetName $AssetName
    if (-not $ExpectedHash) {
      throw "$AssetName was not listed in $SumsName; aborting without installing anything."
    }

    $ActualHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $DestPath).Hash.ToLowerInvariant()
    if ($ActualHash -ne $ExpectedHash) {
      throw "SHA-256 mismatch for $AssetName (expected $ExpectedHash, got $ActualHash); aborting without installing anything."
    }
    Write-Host "  Checksum OK ($($ActualHash.Substring(0, 16))...)" -ForegroundColor Green
  }

  function Stop-RunningSimmy {
    param([Parameter(Mandatory = $true)] [string] $TargetDir)
    try {
      $NormDir = $TargetDir.TrimEnd("\").ToLowerInvariant()
      $Procs = @(Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue)
      foreach ($P in $Procs) {
        $Cmd = if ($P.CommandLine) { $P.CommandLine.ToLowerInvariant() } else { "" }
        $Exe = if ($P.ExecutablePath) { $P.ExecutablePath.ToLowerInvariant() } else { "" }
        if (($Cmd -like "*simmy.win_host*") -or ($Exe -and $Exe.StartsWith($NormDir))) {
          Stop-Process -Id $P.ProcessId -Force -ErrorAction SilentlyContinue
        }
      }
      Start-Sleep -Milliseconds 350
    } catch {
      # Best-effort only.
    }
  }

  function Install-PortableZip {
    param(
      [Parameter(Mandatory = $true)] [string] $ZipPath,
      [Parameter(Mandatory = $true)] [string] $TargetDir,
      [Parameter(Mandatory = $true)] [string] $WorkDir
    )
    Write-Host "  Extracting Simmy into $TargetDir..."
    $StageExtract = Join-Path $WorkDir "extract"
    if (Test-Path -LiteralPath $StageExtract) {
      Remove-Item -LiteralPath $StageExtract -Recurse -Force
    }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::ExtractToDirectory($ZipPath, $StageExtract)

    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $TargetDir) | Out-Null
    if (Test-Path -LiteralPath $TargetDir) {
      Remove-Item -LiteralPath $TargetDir -Recurse -Force
    }
    try {
      Move-Item -LiteralPath $StageExtract -Destination $TargetDir
    } catch {
      Copy-Item -LiteralPath $StageExtract -Destination $TargetDir -Recurse -Force
      Remove-Item -LiteralPath $StageExtract -Recurse -Force -ErrorAction SilentlyContinue
    }

    # Add bin\ to User PATH cleanly without duplicates
    $BinDir = Join-Path $TargetDir "bin"
    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $Parts = @()
    if (-not [string]::IsNullOrWhiteSpace($UserPath)) {
      $Parts = @($UserPath -split ";" | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
    }
    if ($Parts -notcontains $BinDir) {
      $NewUserPath = (@($Parts + $BinDir)) -join ";"
      [Environment]::SetEnvironmentVariable("Path", $NewUserPath, "User")
    }

    # Create Start Menu shortcut targeting 100% PSF-signed pythonw.exe
    $StartMenuDir = Join-Path ([Environment]::GetFolderPath("Programs")) "Simmy"
    New-Item -ItemType Directory -Force -Path $StartMenuDir | Out-Null
    $Wsh = New-Object -ComObject WScript.Shell
    $Shortcut = $Wsh.CreateShortcut((Join-Path $StartMenuDir "Simmy.lnk"))
    $Shortcut.TargetPath = Join-Path $TargetDir "brain\python\pythonw.exe"
    $Shortcut.Arguments = "-I -B -m simmy.win_host"
    $Shortcut.WorkingDirectory = $TargetDir
    $Shortcut.IconLocation = Join-Path $TargetDir "simmy.ico"
    $Shortcut.Description = "Simmy - Real-Time Windows Desktop AI Assistant (Google Gemini Live)"
    $Shortcut.Save()
  }

  Write-Host ""
  Write-Host "  Simmy - Windows Desktop AI Assistant" -ForegroundColor White
  Write-Host "  Free Google Gemini tier | Per-user install | No admin required" -ForegroundColor DarkGray
  Write-Host ""

  $TmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("simmy-install-" + [Guid]::NewGuid().ToString("N"))
  New-Item -ItemType Directory -Force -Path $TmpDir | Out-Null

  try {
    $SumsPath = Join-Path $TmpDir $SumsName

    $PrevProgress = $ProgressPreference
    $ProgressPreference = "SilentlyContinue"
    try {
      Write-Host "  [1/3] Downloading checksum manifest ($SumsName)..."
      try {
        Invoke-WebRequest -Uri "$BaseUrl/$SumsName" -OutFile $SumsPath -UseBasicParsing
      } catch {
        throw "Could not download $BaseUrl/$SumsName. Verify your internet connection or check https://github.com/$Repo/releases"
      }
    } finally {
      $ProgressPreference = $PrevProgress
    }

    $InstallDir = if ($env:SIMMY_INSTALL_DIR -and $Method -eq "zip") {
      $env:SIMMY_INSTALL_DIR.Trim()
    } else {
      Join-Path $env:LOCALAPPDATA "Programs\Simmy"
    }

    Stop-RunningSimmy -TargetDir $InstallDir

    if ($Method -eq "msi") {
      Write-Host "  [2/3] Downloading and verifying Windows installer..."
      $MsiPath = Join-Path $TmpDir "Simmy-x64.msi"
      Get-VerifiedAsset -AssetName "Simmy-x64.msi" -DestPath $MsiPath -ManifestPath $SumsPath

      Write-Host "  [3/3] Installing Simmy into $InstallDir..."
      $MsiLog = Join-Path $TmpDir "simmy-msi.log"
      $Proc = Start-Process -FilePath "msiexec.exe" -ArgumentList @("/i", "`"$MsiPath`"", "/qn", "/norestart", "/l*v", "`"$MsiLog`"") -Wait -PassThru
      $MsiOk = ($Proc.ExitCode -eq 0 -or $Proc.ExitCode -eq 3010) -and (Test-Path -LiteralPath (Join-Path $InstallDir "brain\python\pythonw.exe") -PathType Leaf)
      if (-not $MsiOk) {
        Write-Host "  Windows Installer returned code $($Proc.ExitCode); switching automatically to verified portable install..." -ForegroundColor Yellow
        $ZipPath = Join-Path $TmpDir "Simmy-x64-portable.zip"
        Get-VerifiedAsset -AssetName "Simmy-x64-portable.zip" -DestPath $ZipPath -ManifestPath $SumsPath
        Install-PortableZip -ZipPath $ZipPath -TargetDir $InstallDir -WorkDir $TmpDir
      }
    } else {
      Write-Host "  [2/3] Downloading and verifying portable archive..."
      $ZipPath = Join-Path $TmpDir "Simmy-x64-portable.zip"
      Get-VerifiedAsset -AssetName "Simmy-x64-portable.zip" -DestPath $ZipPath -ManifestPath $SumsPath

      Write-Host "  [3/3] Installing Simmy into $InstallDir..."
      Install-PortableZip -ZipPath $ZipPath -TargetDir $InstallDir -WorkDir $TmpDir
    }

    # Refresh PATH in current shell session so `simmy` works right away
    $BinPath = Join-Path $InstallDir "bin"
    if ((Test-Path -LiteralPath $BinPath) -and ($env:Path -notlike "*$BinPath*")) {
      $env:Path = "$env:Path;$BinPath"
    }

    Write-Host ""
    Write-Host "  Simmy installed successfully!" -ForegroundColor Green
    Write-Host "  Location: $InstallDir" -ForegroundColor DarkGray
    Write-Host "  Open from Start Menu -> Simmy, press Ctrl + Shift + Space, or run: simmy" -ForegroundColor White
    Write-Host "  Need a free Gemini API key? Create one at: https://aistudio.google.com/apikey" -ForegroundColor DarkGray
    Write-Host ""

    if ($env:SIMMY_NO_LAUNCH -ne "1") {
      $PythonW = Join-Path $InstallDir "brain\python\pythonw.exe"
      if (Test-Path -LiteralPath $PythonW -PathType Leaf) {
        Write-Host "  Launching Simmy..." -ForegroundColor DarkGray
        Start-Process -FilePath $PythonW -ArgumentList @("-I", "-B", "-m", "simmy.win_host") -WorkingDirectory $InstallDir
      }
    }
  } finally {
    if (Test-Path -LiteralPath $TmpDir) {
      Remove-Item -LiteralPath $TmpDir -Recurse -Force -ErrorAction SilentlyContinue
    }
  }
}

# Everything runs from this final line so an interrupted download runs nothing.
Install-Simmy
