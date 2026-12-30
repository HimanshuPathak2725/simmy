<#
.SYNOPSIS
  Offline PowerShell tab completion for the Simmy CLI (simmy / simmy.exe).

.DESCRIPTION
  Registers a native ArgumentCompleter covering every Simmy CLI subcommand,
  nested subcommand, option flag, fixed choice value, and local file/directory
  path. Self-contained, zero external modules, zero network calls, compatible
  with both Windows PowerShell 5.1 and PowerShell 7+ (pwsh).

.EXAMPLE
  # Enable for the current session:
  . .\scripts\simmy-completion.ps1

.EXAMPLE
  # Enable permanently by adding this line to your PowerShell $PROFILE:
  . "<path-to-simmy>\scripts\simmy-completion.ps1"

.NOTES
  In Windows PowerShell 5.1, CompleteInput does not invoke native argument
  completers for bare '-', '--', or '-<char>' tokens; press Tab after a space
  (e.g. `simmy doctor <Tab>`) or after '--<char>' (e.g. `simmy doctor --p<Tab>`).
  PowerShell 7+ (pwsh) invokes native completers for all flag prefixes.
#>

Register-ArgumentCompleter -Native -CommandName @('simmy', 'simmy.exe') -ScriptBlock {
  param(
    [string] $wordToComplete,
    [System.Management.Automation.Language.CommandAst] $commandAst,
    [int] $cursorPosition
  )

  $newResult = {
    param(
      [string] $Text,
      [string] $ListText,
      [System.Management.Automation.CompletionResultType] $ResultType,
      [string] $ToolTip
    )
    if ([string]::IsNullOrEmpty($ListText)) { $ListText = $Text }
    if ([string]::IsNullOrEmpty($ToolTip)) { $ToolTip = $Text }
    [System.Management.Automation.CompletionResult]::new($Text, $ListText, $ResultType, $ToolTip)
  }

  $matchItems = {
    param(
      [object[]] $Items,
      [string] $Prefix,
      [System.Management.Automation.CompletionResultType] $ResultType
    )
    $cmp = [System.StringComparison]::OrdinalIgnoreCase
    $results = New-Object 'System.Collections.Generic.List[System.Management.Automation.CompletionResult]'
    foreach ($item in $Items) {
      if ([string]::IsNullOrEmpty($Prefix) -or $item.Name.StartsWith($Prefix, $cmp)) {
        $results.Add((& $newResult $item.Name $item.Name $ResultType $item.Help))
      }
    }
    return $results.ToArray()
  }

  $quotePath = {
    param(
      [string] $PathText,
      [string] $QuoteChar
    )
    if ($QuoteChar -eq '"') {
      return '"' + ($PathText -replace '"', '`"') + '"'
    }
    if ($QuoteChar -eq "'") {
      return "'" + ($PathText -replace "'", "''") + "'"
    }
    if ($PathText -match '\s') {
      return "'" + ($PathText -replace "'", "''") + "'"
    }
    return $PathText
  }

  $completePaths = {
    param(
      [string] $Prefix,
      [string[]] $Extensions = @(),
      [switch] $DirectoriesOnly,
      [string[]] $ExcludeTexts = @()
    )
    $cmp = [System.StringComparison]::OrdinalIgnoreCase
    $quoteChar = ''
    $raw = $Prefix
    if ($raw.Length -ge 1 -and ($raw[0] -eq "'" -or $raw[0] -eq '"')) {
      $quoteChar = [string]$raw[0]
      $raw = $raw.Substring(1)
      if ($raw.Length -ge 1 -and $raw[$raw.Length - 1] -eq $quoteChar) {
        $raw = $raw.Substring(0, $raw.Length - 1)
      }
    }

    $sep = [System.IO.Path]::DirectorySeparatorChar
    $hasTrailingSep = ($raw.EndsWith('\') -or $raw.EndsWith('/'))
    $dirPart = ''
    $leafPrefix = ''
    if ([string]::IsNullOrEmpty($raw)) {
      $dirPart = ''
      $leafPrefix = ''
    } elseif ($hasTrailingSep) {
      $dirPart = $raw
      $leafPrefix = ''
    } else {
      $lastSlash = [Math]::Max($raw.LastIndexOf('\'), $raw.LastIndexOf('/'))
      if ($lastSlash -ge 0) {
        $dirPart = $raw.Substring(0, $lastSlash + 1)
        $leafPrefix = $raw.Substring($lastSlash + 1)
      } else {
        $dirPart = ''
        $leafPrefix = $raw
      }
    }

    $searchDir = if ([string]::IsNullOrEmpty($dirPart)) { '.' } else { $dirPart }
    $results = New-Object 'System.Collections.Generic.List[System.Management.Automation.CompletionResult]'
    $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($ex in $ExcludeTexts) {
      if (-not [string]::IsNullOrEmpty($ex)) { [void]$seen.Add($ex) }
    }

    try {
      if (-not (Test-Path -LiteralPath $searchDir -PathType Container)) {
        return $results.ToArray()
      }
      $entries = @(Get-ChildItem -LiteralPath $searchDir -ErrorAction SilentlyContinue | Sort-Object -Property @{ Expression = { -not $_.PSIsContainer } }, Name)
      foreach ($entry in $entries) {
        if (-not [string]::IsNullOrEmpty($leafPrefix) -and -not $entry.Name.StartsWith($leafPrefix, $cmp)) {
          continue
        }
        if ($DirectoriesOnly -and -not $entry.PSIsContainer) {
          continue
        }
        if (-not $entry.PSIsContainer -and $Extensions.Count -gt 0) {
          $extMatch = $false
          foreach ($ext in $Extensions) {
            if ($entry.Extension.Equals($ext, $cmp)) {
              $extMatch = $true
              break
            }
          }
          if (-not $extMatch) { continue }
        }

        $displayPath = if ([string]::IsNullOrEmpty($dirPart)) { $entry.Name } else { $dirPart + $entry.Name }
        if ($entry.PSIsContainer -and -not $displayPath.EndsWith('\') -and -not $displayPath.EndsWith('/')) {
          $displayPath = $displayPath + $sep
        }
        $completionText = & $quotePath $displayPath $quoteChar
        if ($seen.Contains($entry.Name) -or $seen.Contains($completionText) -or $seen.Contains($displayPath)) {
          continue
        }
        [void]$seen.Add($completionText)
        $rType = if ($entry.PSIsContainer) {
          [System.Management.Automation.CompletionResultType]::ProviderContainer
        } else {
          [System.Management.Automation.CompletionResultType]::ProviderItem
        }
        $tip = if ($entry.PSIsContainer) { "Directory: $displayPath" } else { "File: $displayPath" }
        $results.Add((& $newResult $completionText $entry.Name $rType $tip))
      }
    } catch {
      return $results.ToArray()
    }
    return $results.ToArray()
  }

  $item = {
    param([string] $Name, [string] $Help)
    [PSCustomObject]@{ Name = $Name; Help = $Help }
  }

  $topFlags = @(
    (& $item '-h' 'Show help message and exit'),
    (& $item '--help' 'Show help message and exit'),
    (& $item '--version' 'Show program version and exit')
  )

  $helpFlags = @(
    (& $item '-h' 'Show help message and exit'),
    (& $item '--help' 'Show help message and exit')
  )

  $commonFlags = @(
    (& $item '--config' 'TOML config path'),
    (& $item '--key-env' 'Read VENDOR key from env var ENV (VENDOR=ENV)'),
    (& $item '--display' 'Display index (0 = under cursor, N = Nth display)'),
    (& $item '--exclude-app' 'Reserved app exclusion flag (BUNDLE_ID)'),
    (& $item '--capture-backend' 'Screen capture backend (auto | mss)')
  )

  $sttLanguageHelp = 'Spoken language ISO 639-1 code (e.g. en, es, fr, hi) or auto'

  $commands = @(
    (& $item 'run' 'Run the agent loop'),
    (& $item 'doctor' 'Check permissions, keys and providers'),
    (& $item 'models' 'List Google Gemini models from the catalog'),
    (& $item 'key-check' 'Check an API key without sending a model prompt'),
    (& $item 'replay' 'Print a recorded run (JSONL) with its timing table'),
    (& $item 'bench' 'Measure capture and provider latency'),
    (& $item 'serve' 'Listen for v1 app sessions'),
    (& $item 'mcp' 'Expose local brain tools over stdio or HTTP'),
    (& $item 'speech-model' 'Local speech models status (disabled; Gemini-only policy)'),
    (& $item 'update' 'Check GitHub for a signed release or download and verify it')
  )

  $subcommandFlags = @{
    'run' = @(
      $helpFlags + $commonFlags + @(
        (& $item '--provider' 'Model spec, e.g. gemini:gemini-3.5-flash-lite or fake:demo'),
        (& $item '--decider' 'Safety checker: local | fake'),
        (& $item '--text' 'Task text'),
        (& $item '--voice' 'Listen on the microphone'),
        (& $item '--voice-file' 'Use a 16-bit WAV file as the microphone'),
        (& $item '--stt' 'Speech-to-text spec, e.g. gemini:gemini-3.5-flash-lite or fake:<text>'),
        (& $item '--stt-language' $sttLanguageHelp),
        (& $item '--dry-run' 'Print commands, inject nothing (default)'),
        (& $item '--live' 'Inject real input'),
        (& $item '--yes-live' 'Skip interactive live-mode confirmation'),
        (& $item '--max-turns' 'Maximum agent turns'),
        (& $item '--fps' 'Maximum capture frames per second'),
        (& $item '--runs-dir' 'Directory for JSONL run logs'),
        (& $item '--no-tap' 'Disable the input monitor (dry-run only on Windows)'),
        (& $item '--no-confirm' 'Never ask before sensitive actions'),
        (& $item '--check-steps' 'Verify each mutating step on screen in live mode'),
        (& $item '--quiet' 'Hide mapped OS events')
      )
    )
    'doctor' = @(
      $helpFlags + $commonFlags + @(
        (& $item '--ping' 'Send a tiny request to Gemini when GEMINI_API_KEY is set'),
        (& $item '--ping-spec' 'Provider spec to ping (repeatable)'),
        (& $item '--stt' 'Check this speech-to-text spec instead of configured one'),
        (& $item '--stt-language' $sttLanguageHelp)
      )
    )
    'models' = @(
      $helpFlags + @(
        (& $item '--config' 'TOML config path'),
        (& $item '--provider' 'Catalog vendor (gemini)'),
        (& $item '--vision' 'Only models that take images'),
        (& $item '--tools' 'Only models that call tools'),
        (& $item '--json' 'Machine-readable output'),
        (& $item '--refresh' 'Fetch now instead of using the 24 h cache')
      )
    )
    'key-check' = @(
      $helpFlags + $commonFlags + @(
        (& $item '--vendor' 'Vendor to check (gemini)')
      )
    )
    'replay' = @($helpFlags)
    'bench' = @(
      $helpFlags + $commonFlags + @(
        (& $item '-n' 'Number of capture iterations'),
        (& $item '--provider' 'Also ping this provider'),
        (& $item '--provider-n' 'Number of provider ping iterations')
      )
    )
    'serve' = @(
      $helpFlags + @(
        (& $item '--host' 'Bind host (default: 127.0.0.1)'),
        (& $item '--port' 'Bind port (default: 8765)'),
        (& $item '--provider' 'Model spec, e.g. gemini:gemini-3.5-flash-lite or fake:demo'),
        (& $item '--decider' 'Safety checker: local | fake'),
        (& $item '--stt' 'Speech-to-text spec'),
        (& $item '--config' 'TOML config path'),
        (& $item '--stt-language' $sttLanguageHelp),
        (& $item '--runs-dir' 'Write a JSONL timing log per app session here'),
        (& $item '--pointer' 'Legacy pointer option (only off/none accepted)')
      )
    )
    'mcp' = @(
      $helpFlags + @(
        (& $item '--http' 'Serve MCP over HTTP on host:port (e.g. 127.0.0.1:8766)')
      )
    )
    'speech-model' = @($helpFlags)
    'update' = @($helpFlags)
  }

  $nestedCommands = @{
    'speech-model' = @(
      (& $item 'status' 'Show speech model status'),
      (& $item 'install' 'Disabled local speech model install command'),
      (& $item 'remove' 'Disabled local speech model remove command')
    )
    'update' = @(
      (& $item 'check' 'Check whether a verified newer release exists'),
      (& $item 'download' 'Download and verify the signed installer')
    )
  }

  $nestedFlags = @{
    'speech-model:status' = @($helpFlags)
    'speech-model:install' = @($helpFlags)
    'speech-model:remove' = @($helpFlags)
    'update:check' = @(
      $helpFlags + @(
        (& $item '--json' 'Print one JSON object'),
        (& $item '--current' 'Installed version override (default: running version)'),
        (& $item '--platform' 'Target platform (macos-arm64 | windows-x64 | linux-x86_64)')
      )
    )
    'update:download' = @(
      $helpFlags + @(
        (& $item '--json' 'Print one JSON object'),
        (& $item '--current' 'Installed version override (default: running version)'),
        (& $item '--platform' 'Target platform (macos-arm64 | windows-x64 | linux-x86_64)'),
        (& $item '--to' 'Folder for the verified file (created 0700)'),
        (& $item '--progress' 'Emit JSON progress lines on stderr')
      )
    )
  }

  $captureBackends = @(
    (& $item 'auto' 'Automatic capture backend selection'),
    (& $item 'mss' 'Pure-Python mss screen capture backend')
  )
  $geminiVendors = @(
    (& $item 'gemini' 'Google Gemini Free Tier')
  )
  $providerExamples = @(
    (& $item 'gemini:gemini-3.5-flash-lite' 'Google Gemini Free Tier default model'),
    (& $item 'fake:demo' 'Offline scripted demo provider (no API key required)')
  )
  $deciderChoices = @(
    (& $item 'local' 'Offline local safety checker'),
    (& $item 'fake' 'Scripted fake decider for testing')
  )
  $sttExamples = @(
    (& $item 'gemini:gemini-3.5-flash-lite' 'Google Gemini voice transcription'),
    (& $item 'fake:ok' 'Offline scripted STT for testing')
  )
  $sttLanguages = @(
    (& $item 'auto' 'Auto-detect spoken language (default)'),
    (& $item 'ar' 'Arabic'),
    (& $item 'de' 'German'),
    (& $item 'es' 'Spanish'),
    (& $item 'fr' 'French'),
    (& $item 'hi' 'Hindi'),
    (& $item 'ja' 'Japanese'),
    (& $item 'ko' 'Korean'),
    (& $item 'pt-BR' 'Portuguese (Brazil)'),
    (& $item 'ru' 'Russian'),
    (& $item 'zh' 'Chinese')
  )
  $platformChoices = @(
    (& $item 'macos-arm64' 'macOS Apple Silicon (arm64)'),
    (& $item 'windows-x64' 'Windows 64-bit (x64)'),
    (& $item 'linux-x86_64' 'Linux 64-bit (x86_64)')
  )
  $pointerChoices = @(
    (& $item 'off' 'Disable legacy pointer option'),
    (& $item 'none' 'Disable legacy pointer option')
  )

  # Collect strictly prior tokens (before the active word at cursorPosition).
  $elements = @($commandAst.CommandElements)
  $priorTokens = New-Object 'System.Collections.Generic.List[string]'
  for ($i = 1; $i -lt $elements.Count; $i++) {
    $el = $elements[$i]
    if ($el.Extent.EndOffset -lt $cursorPosition) {
      $priorTokens.Add($el.Extent.Text)
    }
  }

  $cmdName = $null
  $cmdIndex = -1
  for ($i = 0; $i -lt $priorTokens.Count; $i++) {
    $tok = $priorTokens[$i]
    if (-not $tok.StartsWith('-')) {
      $cmdName = $tok.ToLowerInvariant()
      $cmdIndex = $i
      break
    }
  }

  # Top level: complete subcommands or global flags.
  if ($null -eq $cmdName) {
    if ($wordToComplete.StartsWith('-')) {
      return (& $matchItems $topFlags $wordToComplete ([System.Management.Automation.CompletionResultType]::ParameterName))
    }
    return (& $matchItems $commands $wordToComplete ([System.Management.Automation.CompletionResultType]::ParameterValue))
  }

  $prevToken = if ($priorTokens.Count -gt 0) { $priorTokens[$priorTokens.Count - 1] } else { '' }
  $prevLower = $prevToken.ToLowerInvariant()

  # Determine nested subcommand for commands that define one (e.g. update, speech-model).
  $nestedName = $null
  if ($nestedCommands.ContainsKey($cmdName)) {
    for ($i = $cmdIndex + 1; $i -lt $priorTokens.Count; $i++) {
      $tok = $priorTokens[$i]
      if (-not $tok.StartsWith('-')) {
        $nestedName = $tok.ToLowerInvariant()
        break
      }
    }
  }

  # Value completions for the immediately preceding flag.
  $valType = [System.Management.Automation.CompletionResultType]::ParameterValue
  switch ($prevLower) {
    '--config' {
      return (& $completePaths $wordToComplete @('.toml'))
    }
    '--voice-file' {
      return (& $completePaths $wordToComplete @('.wav'))
    }
    '--runs-dir' {
      return (& $completePaths $wordToComplete @() -DirectoriesOnly)
    }
    '--to' {
      if ($cmdName -eq 'update' -and $nestedName -eq 'download') {
        return (& $completePaths $wordToComplete @() -DirectoriesOnly)
      }
    }
    '--capture-backend' {
      if ($cmdName -in @('run', 'doctor', 'key-check', 'bench')) {
        return (& $matchItems $captureBackends $wordToComplete $valType)
      }
    }
    '--vendor' {
      if ($cmdName -eq 'key-check') {
        return (& $matchItems $geminiVendors $wordToComplete $valType)
      }
    }
    '--provider' {
      if ($cmdName -eq 'models') {
        return (& $matchItems $geminiVendors $wordToComplete $valType)
      }
      if ($cmdName -in @('run', 'serve', 'bench')) {
        return (& $matchItems $providerExamples $wordToComplete $valType)
      }
    }
    '--decider' {
      if ($cmdName -in @('run', 'serve')) {
        return (& $matchItems $deciderChoices $wordToComplete $valType)
      }
    }
    '--stt' {
      if ($cmdName -in @('run', 'doctor', 'serve')) {
        return (& $matchItems $sttExamples $wordToComplete $valType)
      }
    }
    '--ping-spec' {
      if ($cmdName -eq 'doctor') {
        return (& $matchItems $providerExamples $wordToComplete $valType)
      }
    }
    '--stt-language' {
      if ($cmdName -in @('run', 'doctor', 'serve')) {
        return (& $matchItems $sttLanguages $wordToComplete $valType)
      }
    }
    '--platform' {
      if ($cmdName -eq 'update' -and $nestedName -in @('check', 'download')) {
        return (& $matchItems $platformChoices $wordToComplete $valType)
      }
    }
    '--pointer' {
      if ($cmdName -eq 'serve') {
        return (& $matchItems $pointerChoices $wordToComplete $valType)
      }
    }
    '--host' {
      if ($cmdName -eq 'serve') {
        return (& $matchItems @((& $item '127.0.0.1' 'Loopback address (default)')) $wordToComplete $valType)
      }
    }
    '--port' {
      if ($cmdName -eq 'serve') {
        return (& $matchItems @((& $item '8765' 'Default Simmy brain port')) $wordToComplete $valType)
      }
    }
    '--http' {
      if ($cmdName -eq 'mcp') {
        return (& $matchItems @((& $item '127.0.0.1:8766' 'Default loopback MCP HTTP bind address')) $wordToComplete $valType)
      }
    }
    '--key-env' {
      if ($cmdName -in @('run', 'doctor', 'key-check', 'bench')) {
        return (& $matchItems @((& $item 'gemini=GEMINI_API_KEY' 'Example VENDOR=ENV mapping')) $wordToComplete $valType)
      }
    }
  }

  $paramType = [System.Management.Automation.CompletionResultType]::ParameterName

  # Commands with nested subcommands (update, speech-model).
  if ($nestedCommands.ContainsKey($cmdName)) {
    if ($null -eq $nestedName) {
      if ($wordToComplete.StartsWith('-')) {
        return (& $matchItems $subcommandFlags[$cmdName] $wordToComplete $paramType)
      }
      return (& $matchItems $nestedCommands[$cmdName] $wordToComplete $valType)
    }
    $nestedKey = "$cmdName`:$nestedName"
    if ($nestedFlags.ContainsKey($nestedKey)) {
      return (& $matchItems $nestedFlags[$nestedKey] $wordToComplete $paramType)
    }
    return @()
  }

  # replay accepts flags or a run JSONL file / runs directory.
  if ($cmdName -eq 'replay') {
    if ($wordToComplete.StartsWith('-')) {
      return (& $matchItems $subcommandFlags['replay'] $wordToComplete $paramType)
    }
    $replayResults = New-Object 'System.Collections.Generic.List[System.Management.Automation.CompletionResult]'
    $exclude = @()
    if ([string]::IsNullOrEmpty($wordToComplete) -or 'runs'.StartsWith($wordToComplete, [System.StringComparison]::OrdinalIgnoreCase)) {
      $replayResults.Add((& $newResult 'runs' 'runs' $valType 'Default runs directory (latest JSONL log)'))
      $exclude = @('runs')
    }
    $pathResults = @(& $completePaths $wordToComplete @('.jsonl') -ExcludeTexts $exclude)
    foreach ($pr in $pathResults) {
      $replayResults.Add($pr)
    }
    return $replayResults.ToArray()
  }

  # All other known subcommands complete their defined flags.
  if ($subcommandFlags.ContainsKey($cmdName)) {
    return (& $matchItems $subcommandFlags[$cmdName] $wordToComplete $paramType)
  }

  return @()
}
