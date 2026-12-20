$ErrorActionPreference = "Stop"
$repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$python = Join-Path $repo ".venv\Scripts\python.exe"
$model = Join-Path $repo ".scratch\voice-tiny-en"
if (-not (Test-Path -LiteralPath $python)) {
    throw "Install the OpenSkydive project and Windows voice dependencies first."
}
Push-Location $repo
try {
    if (-not (Test-Path -LiteralPath (Join-Path $model "model.bin")) -or
        -not (Test-Path -LiteralPath (Join-Path $model "tokenizer.json"))) {
        Write-Host "Downloading the English speech model for first use..."
        & $python -c "from huggingface_hub import snapshot_download; snapshot_download('Systran/faster-whisper-tiny.en', allow_patterns=['model.bin','tokenizer.json','vocabulary.*','config.json'], local_dir='.scratch/voice-tiny-en')"
        if ($LASTEXITCODE -ne 0) { throw "Could not download the local speech model." }
    }
    Write-Host "Starting OpenSkydive. Wait for Listening. Esc twice stops voice control."
    $reviewArgs = @()
    $snapshots = Join-Path $repo ".scratch\whisper-models\hub\models--Systran--faster-whisper-base\snapshots"
    if (Test-Path -LiteralPath $snapshots) {
        $review = Get-ChildItem -LiteralPath $snapshots -Directory | Where-Object {
            (Test-Path -LiteralPath (Join-Path $_.FullName "model.bin")) -and
            (Test-Path -LiteralPath (Join-Path $_.FullName "tokenizer.json"))
        } | Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if ($review) { $reviewArgs = @("--voice-review-model", $review.FullName) }
    }
    & $python -m openskydive.cli run --provider chatgpt: --decider local --voice --voice-loop @reviewArgs `
        --voice-model $model --stt whisper-local --stt-language en --live --yes-live --max-turns 12
    if ($LASTEXITCODE -notin @(0, 130)) { throw "OpenSkydive exited with code $LASTEXITCODE" }
} finally {
    Pop-Location
}
