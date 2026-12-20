# Simmy One-Command Windows 11 Installer (Zero Admin / Zero UAC)
#
# Run in PowerShell (Windows PowerShell 5.1 or PowerShell 7):
#   irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex
#
# Optional environment overrides:
#   $env:SIMMY_VERSION        = "v0.2.0"    # Pin a specific release tag (default: latest)
#   $env:SIMMY_INSTALL_METHOD = "msi"       # "msi" (default, per-user silent) or "zip" (portable)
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

  $AssetName = if ($Method -eq "msi") { "Simmy-x64.msi" } else { "Simmy-x64-portable.zip" }
  $SumsName = "SHA256SUMS.txt"

  Write-Host ""
  Write-Host "  Simmy - Real-Time Windows Desktop AI Assistant" -ForegroundColor White
  Write-Host "  100% PSF-signed Python | Strictly INR 0 Google Gemini Free Tier | Zero Admin" -ForegroundColor DarkGray
  Write-Host ""

  $TmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("simmy-install-" + [Guid]::NewGuid().ToString("N"))
  New-Item -ItemType Directory -Force -Path $TmpDir | Out-Null

  try {
    $SumsPath = Join-Path $TmpDir $SumsName
    $AssetPath = Join-Path $TmpDir $AssetName

    $PrevProgress = $ProgressPreference
    $ProgressPreference = "SilentlyContinue"
    try {
      Write-Host "  [1/4] Downloading checksum manifest ($SumsName)..."
      try {
        Invoke-WebRequest -Uri "$BaseUrl/$SumsName" -OutFile $SumsPath -UseBasicParsing
      } catch {
        throw "Could not download $BaseUrl/$SumsName. Verify your internet connection or check https://github.com/$Repo/releases"
      }

      Write-Host "  [2/4] Downloading $AssetName..."
      try {
        Invoke-WebRequest -Uri "$BaseUrl/$AssetName" -OutFile $AssetPath -UseBasicParsing
      } catch {
        throw "Could not download $BaseUrl/$AssetName. Check https://github.com/$Repo/releases"
      }
    } finally {
      $ProgressPreference = $PrevProgress
    }

    Write-Host "  [3/4] Verifying SHA-256 checksum..."
    $ExpectedHash = $null
    foreach ($Line in (Get-Content -LiteralPath $SumsPath)) {
      $Trimmed = $Line.Trim()
      if ([string]::IsNullOrWhiteSpace($Trimmed)) { continue }
      if ($Trimmed -match '^([0-9a-fA-F]{64})\s+\*?(.+)$') {
        $LineHash = $Matches[1].ToLowerInvariant()
        $LineName = $Matches[2].Trim()
        if ($LineName -eq $AssetName) {
          $ExpectedHash = $LineHash
          break
        }
      }
    }
    if (-not $ExpectedHash) {
      throw "$AssetName was not listed in $SumsName; aborting without installing anything."
    }

    $ActualHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $AssetPath).Hash.ToLowerInvariant()
    if ($ActualHash -ne $ExpectedHash) {
      throw "SHA-256 mismatch for $AssetName (expected $ExpectedHash, got $ActualHash); aborting without installing anything."
    }
    Write-Host "        Checksum OK ($($ActualHash.Substring(0, 16))...)" -ForegroundColor Green

    $InstallDir = if ($env:SIMMY_INSTALL_DIR -and $Method -eq "zip") {
      $env:SIMMY_INSTALL_DIR.Trim()
    } else {
      Join-Path $env:LOCALAPPDATA "Programs\Simmy"
    }

    if ($Method -eq "msi") {
      Write-Host "  [4/4] Installing per-user MSI into $InstallDir (zero UAC)..."
      $MsiLog = Join-Path $TmpDir "simmy-msi.log"
      $Proc = Start-Process -FilePath "msiexec.exe" -ArgumentList @("/i", "`"$AssetPath`"", "/qn", "/norestart", "/l*v", "`"$MsiLog`"") -Wait -PassThru
      if ($Proc.ExitCode -ne 0 -and $Proc.ExitCode -ne 3010) {
        throw "msiexec failed with exit code $($Proc.ExitCode). You can retry with portable mode: `$env:SIMMY_INSTALL_METHOD='zip'; irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex"
      }
    } else {
      Write-Host "  [4/4] Extracting portable runtime into $InstallDir..."
      $StageExtract = Join-Path $TmpDir "extract"
      Add-Type -AssemblyName System.IO.Compression.FileSystem
      [System.IO.Compression.ZipFile]::ExtractToDirectory($AssetPath, $StageExtract)

      New-Item -ItemType Directory -Force -Path (Split-Path -Parent $InstallDir) | Out-Null
      if (Test-Path -LiteralPath $InstallDir) {
        Remove-Item -LiteralPath $InstallDir -Recurse -Force
      }
      Move-Item -LiteralPath $StageExtract -Destination $InstallDir

      # Add bin\ to User PATH cleanly without duplicates
      $BinDir = Join-Path $InstallDir "bin"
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
      $Shortcut.TargetPath = Join-Path $InstallDir "brain\python\pythonw.exe"
      $Shortcut.Arguments = "-I -B -m simmy.win_host"
      $Shortcut.WorkingDirectory = $InstallDir
      $Shortcut.IconLocation = Join-Path $InstallDir "simmy.ico"
      $Shortcut.Description = "Simmy - Real-Time Windows Desktop AI Assistant (Google Gemini Live)"
      $Shortcut.Save()
    }

    # Refresh PATH in current shell session so `simmy` works right away
    $BinPath = Join-Path $InstallDir "bin"
    if ((Test-Path -LiteralPath $BinPath) -and ($env:Path -notlike "*$BinPath*")) {
      $env:Path = "$env:Path;$BinPath"
    }

    # Check GEMINI_API_KEY presence across scopes without ever printing its value
    $HasKey = $false
    foreach ($Scope in @("Process", "User", "Machine")) {
      foreach ($VarName in @("GEMINI_API_KEY", "GOOGLE_API_KEY")) {
        if (-not [string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($VarName, $Scope))) {
          $HasKey = $true
          break
        }
      }
      if ($HasKey) { break }
    }

    Write-Host ""
    Write-Host "  Simmy installed successfully!" -ForegroundColor Green
    Write-Host "  Location: $InstallDir" -ForegroundColor DarkGray
    Write-Host "  Open from Start Menu -> Simmy, press Ctrl + Shift + Space, or run: simmy" -ForegroundColor White
    Write-Host ""

    if (-not $HasKey) {
      Write-Host "  Next step - add your free Google AI Studio API key (INR 0, no billing):" -ForegroundColor Yellow
      Write-Host "    1. Create a free key at: https://aistudio.google.com/apikey" -ForegroundColor White
      Write-Host '    2. Run once in PowerShell:' -ForegroundColor White
      Write-Host '       [Environment]::SetEnvironmentVariable("GEMINI_API_KEY", "<your-key>", "User")' -ForegroundColor Cyan
      Write-Host ""
    }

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
