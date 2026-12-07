[CmdletBinding()]
param([string]$CodexPath)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
if (-not $CodexPath) {
    $binary = Get-Command codex.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($binary) { $CodexPath = $binary.Source }
}
if (-not $CodexPath) {
    $bundled = Join-Path $env:LOCALAPPDATA 'OpenAI\Codex\bin'
    $binary = Get-ChildItem -LiteralPath $bundled -Filter 'codex.exe' -Recurse -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($binary) { $CodexPath = $binary.FullName }
}
if (-not $CodexPath) { throw 'Could not locate Codex. Pass -CodexPath with the path to codex.exe.' }
if (-not (Get-Command node.exe -ErrorAction SilentlyContinue)) { throw 'Node.js 22+ is required for the Codex plugin.' }

& python (Join-Path $PSScriptRoot 'package_super_memory_plugins.py')
if ($LASTEXITCODE -ne 0) { throw 'Could not build the OpenViking Super Memory plugins.' }
$market = Join-Path $repo 'dist\super-memory\codex-marketplace'
& $CodexPath plugin marketplace add $market
if ($LASTEXITCODE -ne 0) { throw 'Codex could not register the local marketplace.' }
& $CodexPath plugin add 'openviking-super-memory@openviking-super-memory-local'
if ($LASTEXITCODE -ne 0) { throw 'Codex could not install the OpenViking Super Memory plugin.' }
Write-Host 'Open a new Codex chat and review the OpenViking Super Memory hooks in Settings > Hooks.'
