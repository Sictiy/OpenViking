[CmdletBinding()]
param(
    [ValidateRange(1024, 65535)][int]$Port = 19433,
    [string]$ModelConfig,
    [string]$DataDirectory = (Join-Path $env:LOCALAPPDATA 'OpenViking\SuperMemory'),
    [switch]$BuildStudio,
    [string]$LocalEmbeddingModel,
    [switch]$NoModelConfig,
    [switch]$NoLocalEmbedding,
    [switch]$DownloadLocalEmbedding
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$studio = Join-Path $repo 'web-studio'
$studioIndex = Join-Path $studio 'dist\index.html'
if ($BuildStudio -or (-not $env:OPENVIKING_WEB_STUDIO_DIR -and -not (Test-Path -LiteralPath $studioIndex -PathType Leaf))) {
    $npm = Get-Command npm.cmd -ErrorAction Stop
    Push-Location $studio
    try {
        & $npm.Source ci --no-audit --no-fund
        if ($LASTEXITCODE -ne 0) { throw 'Could not install OpenViking Studio dependencies.' }
        & $npm.Source run build -- --base=/studio/
        if ($LASTEXITCODE -ne 0) { throw 'Could not build OpenViking Studio.' }
    } finally {
        Pop-Location
    }
}
$python = Join-Path $repo '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    & python -m venv (Join-Path $repo '.venv')
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.10+ could not create the OpenViking environment.' }
}

$wheelVersion = & $python -c "from importlib.metadata import distributions; print(next((d.version for d in distributions() if d.name.lower() == 'openviking'), ''))"
if ($LASTEXITCODE -ne 0) { throw 'The local Python environment is not usable.' }
if ($wheelVersion -ne '0.5.7') {
    & $python -m pip --disable-pip-version-check install 'openviking==0.5.7'
    if ($LASTEXITCODE -ne 0) { throw 'Could not install the OpenViking 0.5.7 Windows runtime.' }
}
if (-not $NoLocalEmbedding) {
    $hasLocalEmbeddingRuntime = & $python -c "import importlib.util; print(all(importlib.util.find_spec(name) for name in ('onnxruntime', 'numpy')))"
    if ($hasLocalEmbeddingRuntime -ne 'True') {
        & $python -m pip --disable-pip-version-check install onnxruntime numpy
        if ($LASTEXITCODE -ne 0) { throw 'Could not install the local embedding runtime.' }
    }
}

if ($env:USERPROFILE -and -not $PSBoundParameters.ContainsKey('ModelConfig') -and -not $NoModelConfig) {
    $candidate = Join-Path $env:USERPROFILE '.openviking\ov.conf'
    if (Test-Path -LiteralPath $candidate -PathType Leaf -ErrorAction SilentlyContinue) {
        $hasVlm = & $python -c @'
import json
import sys
from pathlib import Path

try:
    config = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8-sig'))
except (OSError, ValueError):
    config = None
print(isinstance(config, dict) and 'vlm' in config)
'@ $candidate
        if ($hasVlm -eq 'True') {
            $ModelConfig = $candidate
            Write-Host "Detected OpenViking model config: $ModelConfig"
        }
    }
}

Push-Location $repo
try {
    $modelArgs = @()
    if ($ModelConfig) { $modelArgs = @('--model-config', (Resolve-Path -LiteralPath $ModelConfig).Path) }
    if ($LocalEmbeddingModel) { $modelArgs += @('--local-embedding-model', $LocalEmbeddingModel) }
    if ($NoLocalEmbedding) { $modelArgs += '--no-local-embedding' }
    if ($DownloadLocalEmbedding) { $modelArgs += '--download-local-embedding' }
    & $python -m scripts.super_memory_local --data-directory $DataDirectory --port $Port @modelArgs
    if ($LASTEXITCODE -ne 0) { throw "OpenViking exited with code $LASTEXITCODE." }
} finally {
    Pop-Location
}
