param([string]$Output = 'dist\MAE-Agent-Windows')
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$maeUvCommand = Get-Command uv -ErrorAction SilentlyContinue
if ($maeUvCommand) { $maeBuildUv = $maeUvCommand.Source }
elseif (Test-Path -LiteralPath '.local\uv-tool\bin\uv.exe') { $maeBuildUv = Join-Path $PSScriptRoot '.local\uv-tool\bin\uv.exe' }
else { throw 'Zum Bauen wird uv benötigt. Die fertige EXE benötigt kein uv.' }
$env:UV_CACHE_DIR = Join-Path $PSScriptRoot '.local\uv-cache'
& $maeBuildUv sync --frozen --group build
if ($LASTEXITCODE -ne 0) { throw 'Build-Umgebung konnte nicht vorbereitet werden.' }
& $maeBuildUv run --frozen --group build python scripts/build_windows.py --output $Output
if ($LASTEXITCODE -ne 0) { throw 'Windows-Paket konnte nicht vollständig gebaut werden.' }
