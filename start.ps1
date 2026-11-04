param(
    [ValidateRange(1024, 65535)][int]$Port = 8000,
    [switch]$Rebuild,
    [switch]$SkipBuild
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

$maeUvCommand = Get-Command uv -ErrorAction SilentlyContinue
if ($maeUvCommand) {
    $maeUv = $maeUvCommand.Source
} elseif (Test-Path -LiteralPath '.local\uv-tool\bin\uv.exe') {
    $maeUv = Join-Path $PSScriptRoot '.local\uv-tool\bin\uv.exe'
} else {
    throw 'uv fehlt. Bitte uv installieren: https://docs.astral.sh/uv/getting-started/installation/'
}

& $maeUv sync --frozen
if ($LASTEXITCODE -ne 0) { throw 'uv sync ist fehlgeschlagen.' }

if ($Rebuild -and $SkipBuild) {
    throw '-Rebuild und -SkipBuild dürfen nicht gleichzeitig verwendet werden.'
}
& $maeUv run --frozen python -m app.frontend_assets
$maeBundleValid = $LASTEXITCODE -eq 0
if ($Rebuild -or -not $maeBundleValid) {
    if ($SkipBuild) { throw 'Die mitgelieferte Oberfläche fehlt oder passt nicht zum Quellcode. Bitte ohne -SkipBuild starten.' }
    & $maeUv run --frozen python scripts/build_frontend.py
    if ($LASTEXITCODE -ne 0) { throw 'Der native Frontend-Build ist fehlgeschlagen.' }
    & $maeUv run --frozen python -m app.frontend_assets
    if ($LASTEXITCODE -ne 0) { throw 'Das gebaute Oberflächenpaket ist unvollständig.' }
}

$maeArguments = @('run', '--frozen', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', "$Port")
if (Test-Path -LiteralPath '.env') { $maeArguments += @('--env-file', '.env') }
Write-Host "MAE Agent: http://127.0.0.1:$Port"
& $maeUv @maeArguments
exit $LASTEXITCODE
